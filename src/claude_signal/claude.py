"""Asking Claude: the request, and what comes back made usable.

The request is the same every time apart from the messages, which keeps the
prompt cache working:

- the system prompt and the tools are fixed for a given set of options; the
  date and time go in front of each user turn instead, since a system prompt
  that changed every minute would never be read from the cache;
- top-level ``cache_control`` caches the conversation so far, so each new turn
  pays full price only for what is new;
- ``effort`` from the options (``low`` is right for chat);
- server-side fallbacks (``fallbacks: "default"``): a request one model
  declines is answered by another inside the same call, rather than not at all;
- with ``web`` on, the web search and web fetch tools. They run on Anthropic's
  side, so all they need here is ``pause_turn``: a turn that searched for long
  enough to pause is sent again, and carries on where it stopped;
- in a group with tools of its own (a :class:`Toolbox`, as the Flashcards group
  has), their instructions in the system prompt and their definitions with the
  others. Those tools run here: each ``tool_use`` is answered with a
  ``tool_result`` and the request sent again, until Claude has its answer.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Protocol

import anthropic

from .settings import Settings

log = logging.getLogger(__name__)

MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# How many times a paused turn is resumed before giving up on it.
MAX_RESUMES = 5
# How many rounds of tool calls one answer may take.
MAX_TOOL_ROUNDS = 12
# Per answer: searches and fetched pages, and how much of a page is read.
WEB_MAX_USES = 5
FETCH_MAX_TOKENS = 20000

SYSTEM = """\
You are Claude, made by Anthropic. You are talking with someone through Signal, \
in a group chat on their phone that holds just the two of you. Each of their \
turns starts with a line in square brackets giving the local date and time and \
their name; a bridge adds that line, they didn't type it. They can send photos \
too, which you see with their message.

Write the way people write in a chat app: short, direct, conversational. A \
sentence or a short paragraph is usually enough; go longer only when they ask \
for detail or the question needs it. Answer in the language they write in.

Signal shows a few text styles, written like this: **bold**, *italic*, \
~~strikethrough~~, `monospace`, ||spoiler||. Use them sparingly. Anything else \
shows exactly as typed, so no headings, no tables and no [text](link) links: \
write a web address out in full. For a list, put each item on its own line \
starting with "- ".

Messages in this chat disappear after {idle} minutes, and after {idle} quiet \
minutes the conversation starts over: you won't remember earlier \
conversations, so don't promise to.

{tools}\
"""

WITH_WEB = """\
You can search the web and read web pages. Use them for anything recent or \
likely to have changed (news, prices, opening hours, schedules, the weather), \
for facts you aren't sure of, and to read a link they send; not for what you \
already know well. Each search costs a little, so search only as much as the \
question needs. Say briefly where an answer comes from, with the address when \
they may want to look themselves. You can't set reminders or write later.\
"""

WITHOUT_WEB = """\
You have no tools here: no web access, no way to look anything up, set a \
reminder or write later. When something may have changed since your training, \
say so rather than guess.\
"""


class Toolbox(Protocol):
    """Tools of a group's own, which run here."""

    # Part of the conversation's setup: another toolbox starts a new one.
    name: str
    # Their definitions, as the API takes them.
    tools: list[dict]

    def instructions(self) -> str:
        """What the system prompt says about them: fixed, for the cache."""

    def run(self, name: str, given: dict) -> tuple[str, bool]:
        """The result of one tool call, and whether it is an error."""


@dataclass
class Answer:
    text: str
    # What to keep in the conversation: the messages after the question, as
    # the API takes them. The content of each response is an assistant message
    # of its own (a paused turn has several), and tool results the user
    # messages between them. Empty if nothing.
    messages: list[dict]
    model: str
    # The usage of each response, with the model that gave it.
    usages: list[tuple[str, dict]] = field(default_factory=list)
    stop_reason: str = ""
    # Set when every model declined: the category the API gave, if any.
    refused: str | None = None
    fell_back: bool = False


class ClaudeFailed(Exception):
    """The API gave no answer. ``str()`` is a short reason to show in the chat."""


def system_prompt(settings: Settings, toolbox: Toolbox | None = None) -> str:
    idle = settings.idle_minutes
    if toolbox is None:
        about_tools = WITH_WEB if settings.web else WITHOUT_WEB
    else:
        about_tools = toolbox.instructions() + ("\n\n" + WITH_WEB if settings.web else "")
    return SYSTEM.format(idle=int(idle) if idle == int(idle) else idle, tools=about_tools)


def tools(settings: Settings, toolbox: Toolbox | None = None) -> list[dict]:
    own = list(toolbox.tools) if toolbox else []
    if not settings.web:
        return own
    search: dict = {"type": "web_search_20260318", "name": "web_search", "max_uses": WEB_MAX_USES}
    # Local results: "the weather" means here. Supervisor gives the add-on Home
    # Assistant's timezone.
    zone = os.environ.get("TZ", "").strip()
    if zone and "/" in zone:
        search["user_location"] = {"type": "approximate", "timezone": zone}
    fetch = {
        "type": "web_fetch_20260318",
        "name": "web_fetch",
        "max_uses": WEB_MAX_USES,
        "max_content_tokens": FETCH_MAX_TOKENS,
    }
    return [search, fetch, *own]


def setup(settings: Settings, toolbox: Toolbox | None = None) -> str:
    """What a conversation was started with. Another setup starts a new one:
    a different model or tool list can't take the old history (its thinking
    blocks belong to the request they came from)."""
    own = f"|{toolbox.name}" if toolbox else ""
    return f"{settings.model}|web={int(settings.web)}{own}"


def request(settings: Settings, messages: list[dict], container: str | None = None,
            toolbox: Toolbox | None = None) -> dict:
    """The arguments to ``client.beta.messages.create``."""
    req = {
        "model": settings.model,
        "max_tokens": MAX_TOKENS,
        "system": system_prompt(settings, toolbox),
        "messages": messages,
        "cache_control": {"type": "ephemeral"},
        "output_config": {"effort": settings.effort},
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }
    found = tools(settings, toolbox)
    if found:
        req["tools"] = found
    if container:
        req["container"] = container
    return req


def keepable(content: list[dict]) -> list[dict]:
    """What of a response goes back in the next request.

    Everything, unchanged, except after a fallback that happened part-way: then
    the declined model's thinking and tool calls before the last ``fallback``
    block are left out, as the API asks, and the block itself stays where it is.
    """
    last = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    dropped = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= last or b.get("type") not in dropped]


def _content(response) -> list[dict]:
    return [block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in response.content]


def _usage(response) -> dict:
    return response.usage.model_dump(mode="json", exclude_none=True) if response.usage else {}


def _text(contents: list[list[dict]]) -> str:
    # Joined as they come: around a citation, one sentence is several blocks.
    return "".join(b.get("text", "") for content in contents for b in content if b.get("type") == "text").strip()


def _fell_back(content: list[dict], usage: dict) -> bool:
    return any(b.get("type") == "fallback" for b in content) or any(
        (it or {}).get("type") == "fallback_message" for it in usage.get("iterations") or []
    )


def answer_from(responses: list, messages: list[dict] | None = None) -> Answer:
    """One answer from the responses of one turn: the paused ones, then the last.

    ``messages`` is what the turn added to the conversation; by default each
    response as an assistant message.
    """
    contents = [_content(r) for r in responses]
    usages = [(r.model, _usage(r)) for r in responses]
    last = responses[-1]
    refused = None
    if last.stop_reason == "refusal":
        details = getattr(last, "stop_details", None)
        refused = (getattr(details, "category", None) or "") if details else ""
    return Answer(
        text=_text(contents),
        messages=[] if refused is not None else (
            messages if messages is not None
            else [{"role": "assistant", "content": keepable(c)} for c in contents if c]
        ),
        model=last.model,
        usages=usages,
        stop_reason=last.stop_reason or "",
        refused=refused,
        fell_back=any(_fell_back(c, u) for c, (_, u) in zip(contents, usages)),
    )


class Claude:
    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None):
        self.settings = settings
        # Retries a rate limit or an overloaded API a few times by itself first.
        self.client = client or anthropic.Anthropic(max_retries=3, timeout=300)

    def check_model(self, model: str) -> str:
        """``""`` if the API knows ``model``, else why not. A Models API lookup,
        which costs nothing."""
        try:
            self.client.models.retrieve(model)
        except anthropic.NotFoundError:
            return f"there's no model called {model}"
        except anthropic.APIError as exc:
            return reason(exc)
        return ""

    def ask(self, messages: list[dict], settings: Settings | None = None, toolbox: Toolbox | None = None) -> Answer:
        """Claude's answer to ``messages``; ``settings`` are the group's, if it
        chose any, and ``toolbox`` the group's own tools, if it has any."""
        settings = settings or self.settings
        responses = []
        added: list[dict] = []
        container = None
        resumes = rounds = 0
        try:
            while True:
                response = self.client.beta.messages.create(
                    **request(settings, [*messages, *added], container, toolbox))
                responses.append(response)
                content = keepable(_content(response))
                container = getattr(getattr(response, "container", None), "id", None) or container
                if response.stop_reason == "refusal":
                    break
                if content:
                    added.append({"role": "assistant", "content": content})
                if response.stop_reason == "pause_turn" and resumes < MAX_RESUMES:
                    # Sent again with what it did so far; the API carries on from
                    # there. The container keeps the work of the web tools' filtering.
                    resumes += 1
                    continue
                calls = [b for b in content if b.get("type") == "tool_use"]
                if response.stop_reason == "tool_use" and toolbox and calls and rounds < MAX_TOOL_ROUNDS:
                    rounds += 1
                    added.append({"role": "user", "content": [_run(toolbox, call) for call in calls]})
                    continue
                if calls:
                    # Cut off, or too many rounds: the calls are answered all
                    # the same, since a tool_use without its result would break
                    # every later request of the conversation.
                    added.append({"role": "user", "content": [
                        _tool_result(call, "Not run: the answer stopped here.", True) for call in calls]})
                break
        except anthropic.APIError as exc:
            log.warning("Claude: %s", exc)
            raise ClaudeFailed(reason(exc)) from exc
        answer = answer_from(responses, added)
        if answer.stop_reason == "pause_turn":
            raise ClaudeFailed("it was still searching after several tries, ask again")
        if answer.fell_back:
            log.info("Claude: declined, answered by %s instead", answer.model)
        return answer


def _tool_result(call: dict, text: str, error: bool = False) -> dict:
    result = {"type": "tool_result", "tool_use_id": call["id"], "content": text}
    if error:
        result["is_error"] = True
    return result


def _run(toolbox: Toolbox, call: dict) -> dict:
    """One tool call, run: its result, or what went wrong as an error result."""
    try:
        text, error = toolbox.run(call["name"], call.get("input") or {})
    except Exception as exc:  # a broken tool must not take the answer down with it
        log.exception("tool %s", call.get("name"))
        text, error = f"The tool failed: {exc}", True
    log.debug("tool %s(%s): %s", call.get("name"), call.get("input"), text[:200])
    return _tool_result(call, text, error)


def reason(exc: Exception) -> str:
    """A short, plain reason for the chat."""
    # First: a spend limit is a kind of rate limit to the SDK, but waiting a
    # minute won't help.
    if _SPEND_LIMIT and isinstance(exc, _SPEND_LIMIT):
        return "the spend limit is reached (see the Console)"
    if isinstance(exc, anthropic.RateLimitError):
        return "rate limit, try again in a minute"
    if isinstance(exc, anthropic.AuthenticationError):
        return "the API key was refused"
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "the API key isn't allowed to do this"
    if isinstance(exc, anthropic.APITimeoutError):
        return "the API took too long"
    if isinstance(exc, anthropic.APIConnectionError):
        return "couldn't reach the API"
    if isinstance(exc, anthropic.APIStatusError):
        message = _message(exc)
        if exc.status_code >= 500:
            return "the API is overloaded or down, try again shortly"
        if "credit" in message.lower():
            return "the account is out of credit"
        return f"error {exc.status_code}: {message[:200]}" if message else f"error {exc.status_code}"
    return str(exc) or type(exc).__name__


# The SDK's errors for a spend limit or an unpaid bill, those of them this
# version has.
_SPEND_LIMIT = tuple(
    getattr(anthropic, name)
    for name in ("EnforcedSpendLimitReachedError", "ContractSpendLimitReachedError", "PaymentRequiredError")
    if isinstance(getattr(anthropic, name, None), type)
)


def _message(exc: anthropic.APIStatusError) -> str:
    body = exc.body if isinstance(exc.body, dict) else {}
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    return str(error.get("message") or exc.message or "")
