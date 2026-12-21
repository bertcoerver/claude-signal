"""Asking Claude: the request, and what comes back made usable.

The request is the same every time apart from the messages, which keeps the
prompt cache working:

- the system prompt is fixed; the date and time go in front of each user turn
  instead, since a system prompt that changed every minute would never be
  read from the cache;
- top-level ``cache_control`` caches the conversation so far, so each new turn
  pays full price only for what is new;
- ``effort`` from the options (``low`` is right for chat);
- server-side fallbacks (``fallbacks: "default"``): a request one model
  declines is answered by another inside the same call, rather than not at all.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import anthropic

from .settings import Settings

log = logging.getLogger(__name__)

MAX_TOKENS = 16000
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM = """\
You are Claude, made by Anthropic. You are talking with someone through Signal, \
in a group chat on their phone that holds just the two of you. Each of their \
turns starts with a line in square brackets giving the local date and time and \
their name; a bridge adds that line, they didn't type it.

Write the way people write in a chat app: short, direct, conversational. A \
sentence or a short paragraph is usually enough; go longer only when they ask \
for detail or the question needs it. Use plain text: Signal shows Markdown \
symbols as they are, so no headings, no asterisks for bold, no tables and no \
code fences. For a list, put each item on its own line starting with "- ". \
Answer in the language they write in.

Messages in this chat disappear after {idle} minutes, and after {idle} quiet \
minutes the conversation starts over: you won't remember earlier \
conversations, so don't promise to. You have no tools here: no web access, no \
way to look anything up, set a reminder or write later. When something may \
have changed since your training, say so rather than guess.\
"""


@dataclass
class Answer:
    text: str
    # The whole content to keep in the conversation; empty if nothing should be.
    content: list[dict]
    model: str
    usage: dict
    stop_reason: str = ""
    # Set when every model declined: the category the API gave, if any.
    refused: str | None = None
    fell_back: bool = False
    extra: dict = field(default_factory=dict)


class ClaudeFailed(Exception):
    """The API gave no answer. ``str()`` is a short reason to show in the chat."""


def system_prompt(settings: Settings) -> str:
    idle = settings.idle_minutes
    return SYSTEM.format(idle=int(idle) if idle == int(idle) else idle)


def request(settings: Settings, messages: list[dict]) -> dict:
    """The arguments to ``client.beta.messages.create``."""
    return {
        "model": settings.model,
        "max_tokens": MAX_TOKENS,
        "system": system_prompt(settings),
        "messages": messages,
        "cache_control": {"type": "ephemeral"},
        "output_config": {"effort": settings.effort},
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }


def keepable(content: list[dict]) -> list[dict]:
    """What of an answer goes back in the next request.

    Everything, unchanged, except after a fallback that happened part-way: then
    the declined model's thinking and tool calls before the last ``fallback``
    block are left out, as the API asks, and the block itself stays where it is.
    """
    last = max((i for i, b in enumerate(content) if b.get("type") == "fallback"), default=-1)
    dropped = {"thinking", "redacted_thinking", "tool_use"}
    return [b for i, b in enumerate(content) if i >= last or b.get("type") not in dropped]


def answer_from(response) -> Answer:
    content = [block.model_dump(mode="json", by_alias=True, exclude_none=True) for block in response.content]
    usage = response.usage.model_dump(mode="json", exclude_none=True) if response.usage else {}
    text = "\n\n".join(b["text"].strip() for b in content if b.get("type") == "text" and b.get("text", "").strip())
    fell_back = any(b.get("type") == "fallback" for b in content) or any(
        (it or {}).get("type") == "fallback_message" for it in usage.get("iterations") or []
    )
    refused = None
    if response.stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        refused = (getattr(details, "category", None) or "") if details else ""
    return Answer(
        text=text,
        content=[] if refused is not None else keepable(content),
        model=response.model,
        usage=usage,
        stop_reason=response.stop_reason or "",
        refused=refused,
        fell_back=fell_back,
    )


class Claude:
    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None):
        self.settings = settings
        # Retries a rate limit or an overloaded API a few times by itself first.
        self.client = client or anthropic.Anthropic(max_retries=3, timeout=300)

    def ask(self, messages: list[dict]) -> Answer:
        try:
            response = self.client.beta.messages.create(**request(self.settings, messages))
        except anthropic.APIError as exc:
            log.warning("Claude: %s", exc)
            raise ClaudeFailed(reason(exc)) from exc
        answer = answer_from(response)
        if answer.fell_back:
            log.info("Claude: declined, answered by %s instead", answer.model)
        return answer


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
