"""From a message in the group to Claude's answer there.

Each group (each ``to``) has a queue and a thread working through it, so a
group's messages are answered in order and one group's slow answer doesn't hold
up another's. Messages that arrive while Claude is still answering wait in the
queue, and are then taken together as one turn: three quick messages get one
answer, not three.

These commands are the bot's own, at the start of a message:

``/new``
    Forget the conversation now. Anything after it starts the new one.
``/cost``
    What the answers cost today and this month (see :mod:`.usage`).
``/model [name]``, ``/effort [level]``
    Say, or change, which model answers in this group and how hard it thinks
    (see :mod:`.choices`). A new model starts a new conversation; ``default``
    goes back to the add-on's options. The group's description says what is
    set, and is updated when that changes.
``/help``
    These commands.

Anything else, a ``/word`` included, goes to Claude as written.

The Flashcards group (the group named by the ``flashcards_group`` option) is
answered the same way, but Claude studies with you there, with the study
database as its tools (see :mod:`.flashcards`).
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from datetime import datetime

from .choices import MODELS, Choices, description, model_id, model_name
from .claude import Answer, ClaudeFailed, setup
from .conversations import Conversations
from .flashcards import Flashcards
from .pieces import pieces
from .rssignal import SendFailed
from .settings import EFFORTS, Settings
from .usage import Ledger

log = logging.getLogger(__name__)

# Signal stops showing "typing…" after about 15 seconds unless told again.
TYPING_EVERY = 10

_COMMAND = re.compile(r"^/(new|cost|model|effort|help)\b\s*(.*)$", re.IGNORECASE | re.DOTALL)

HELP = f"""\
/new: start a new conversation (also after {{idle}} quiet minutes)
/cost: what the answers cost today and this month
/model: which model answers; /model {"|".join(MODELS)} or a model id to change it, /model default to go back
/effort: how hard it thinks; /effort {"|".join(EFFORTS)}, or default
/help: this list"""


def command(text: str) -> tuple[str, str]:
    """``("new", "rest")`` for a message that starts with a command, else ``("", text)``."""
    match = _COMMAND.match(text.strip())
    if not match:
        return "", text.strip()
    return match.group(1).lower(), match.group(2).strip()


# What the API takes as an image, and how big: 5 MB each.
IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
IMAGE_MAX_BYTES = 5 * 1024 * 1024


def attachments(given) -> list[dict]:
    """Content blocks for what came with a message: each photo as an image, and
    a line about anything Claude can't see, so it can say so."""
    blocks: list[dict] = []
    for item in given if isinstance(given, list) else []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("content_type") or "").lower()
        data = item.get("data")
        what = item.get("filename") or kind or "a file"
        if kind in IMAGE_TYPES and isinstance(data, str) and data:
            if len(data) * 3 // 4 > IMAGE_MAX_BYTES:
                blocks.append({"type": "text", "text": f"[They sent a photo too large for you to see ({what}).]"})
                continue
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}})
            if item.get("caption"):
                blocks.append({"type": "text", "text": str(item["caption"])})
        else:
            blocks.append({"type": "text", "text": f"[They sent something you can't see: {what}.]"})
    return blocks


def heading(when: float, name: str, status: str = "") -> str:
    stamp = datetime.fromtimestamp(when).astimezone().strftime("%A %d %B %Y, %H:%M")
    return "[" + " · ".join(part for part in (stamp, name, status) if part) + "]"


# Groups where "typing…" last failed, so the log says so once, not every 10 s.
_typing_failed: set[str] = set()


class Typing:
    """Shows "typing…" in a group, again every few seconds, until stopped."""

    def __init__(self, rssignal, to: str, every: float = TYPING_EVERY):
        self.rssignal, self.to, self.every = rssignal, to, every
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="claude-signal-typing", daemon=True)

    def _say(self, stop: bool = False) -> None:
        try:
            self.rssignal.typing(self.to, stop=stop)
        except SendFailed as exc:
            if self.to not in _typing_failed:
                _typing_failed.add(self.to)
                log.warning("Couldn't show typing in %s: %s", self.to, exc)
            return
        if self.to in _typing_failed:
            _typing_failed.discard(self.to)
            log.info("Typing shows in %s again.", self.to)

    def _run(self) -> None:
        while True:
            self._say()
            if self._stop.wait(self.every):
                return

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=20)
        self._say(stop=True)


class Bot:
    def __init__(
        self,
        *,
        claude,
        rssignal,
        conversations: Conversations,
        ledger: Ledger,
        settings: Settings | None = None,
        choices: Choices | None = None,
        flashcards: Flashcards | None = None,
        clock=time.time,
        typing_every: float = TYPING_EVERY,
    ):
        self.claude = claude
        self.settings = settings or Settings()
        self.choices = choices or Choices(None)
        self.flashcards = flashcards
        # Descriptions tried in this run, so one that fails isn't tried again
        # with every message.
        self._described: dict[str, str] = {}
        self.rssignal = rssignal
        self.conversations = conversations
        self.ledger = ledger
        self.clock = clock
        self.typing_every = typing_every
        self._queues: dict[str, queue.Queue] = {}
        self._lock = threading.Lock()
        # How many received messages are not yet dealt with; for wait().
        self._open = 0
        self._done = threading.Condition()

    # --- receiving ----------------------------------------------------------

    def receive(self, message: dict) -> None:
        """Queue a message for its group's thread; returns at once."""
        to = message["to"]
        with self._done:
            self._open += 1
        with self._lock:
            jobs = self._queues.get(to)
            if jobs is None:
                jobs = self._queues[to] = queue.Queue()
                threading.Thread(target=self._work, args=(to, jobs), name="claude-signal-group", daemon=True).start()
        jobs.put(message)

    def wait(self, timeout: float = 10) -> bool:
        """Until every message received so far is answered. For tests."""
        with self._done:
            return self._done.wait_for(lambda: self._open == 0, timeout)

    def _work(self, to: str, jobs: queue.Queue) -> None:
        while True:
            batch = [jobs.get()]
            while True:
                try:
                    batch.append(jobs.get_nowait())
                except queue.Empty:
                    break
            try:
                self.handle(to, batch)
            except Exception:  # a thread that dies here would silence the group for good
                log.exception("answering in %s", to)
            finally:
                with self._done:
                    self._open -= len(batch)
                    self._done.notify_all()

    # --- answering ----------------------------------------------------------

    def handle(self, to: str, batch: list[dict]) -> None:
        """Answer what was written in one group since the last answer."""
        parts: list[dict] = []  # content blocks for Claude, in the order written
        name = ""
        study = bool(self.flashcards) and any(self.flashcards.is_for(m.get("group")) for m in batch)
        for message in batch:
            name = name or str(message.get("from_name") or "")
            cmd, rest = command(str(message.get("text") or ""))
            if cmd and parts:
                self.turn(to, parts, name, study)  # what came before the command first
                parts = []
            if cmd == "new":
                self.conversations.reset(to)
                log.info("%s: new conversation", to)
                if not rest and not message.get("attachments"):
                    self.say(to, "New conversation.")
            elif cmd == "cost":
                self.say(to, self.ledger.summary(self.clock()))
                continue
            elif cmd == "model":
                self.say(to, self.set_model(to, rest))
                continue
            elif cmd == "effort":
                self.say(to, self.set_effort(to, rest))
                continue
            elif cmd == "help":
                idle = self.settings.idle_minutes
                self.say(to, HELP.format(idle=int(idle) if idle == int(idle) else idle))
                continue
            parts.extend(attachments(message.get("attachments")))
            if rest:
                parts.append({"type": "text", "text": rest})
        if parts:
            self.turn(to, parts, name, study)
        self.describe(to)

    # --- settings -----------------------------------------------------------

    def current(self, to: str) -> Settings:
        """The settings Claude answers with in this group."""
        return self.choices.settings(to, self.settings)

    def _now_set(self, to: str) -> str:
        s = self.current(to)
        return f"{model_name(s.model)} ({s.model}), effort {s.effort}"

    def set_model(self, to: str, given: str) -> str:
        if not given:
            return f"Now: {self._now_set(to)}.\nChange it with /model {'|'.join(MODELS)}, a model id, or default."
        before = self.current(to).model
        if given.strip().lower() == "default":
            self.choices.choose(to, model=None)
        else:
            model = model_id(given)
            if model == before:
                return f"Already {model_name(model)}."
            problem = self.claude.check_model(model)
            if problem:
                return f"Not changed: {problem}."
            self.choices.choose(to, model=model)
        if self.current(to).model == before:
            return f"Now: {self._now_set(to)}."
        # Another model can't carry on the conversation (its thinking belongs
        # to the model that wrote it), so it starts over.
        self.conversations.reset(to)
        log.info("%s: model now %s", to, self.current(to).model)
        return f"Now: {self._now_set(to)}. New conversation."

    def set_effort(self, to: str, given: str) -> str:
        if not given:
            return f"Now: {self._now_set(to)}.\nChange it with /effort {'|'.join(EFFORTS)}, or default."
        given = given.strip().lower()
        if given == "default":
            self.choices.choose(to, effort=None)
        elif given in EFFORTS:
            self.choices.choose(to, effort=given)
        else:
            return f"Not changed: effort is one of {', '.join(EFFORTS)}, or default."
        log.info("%s: effort now %s", to, self.current(to).effort)
        return f"Now: {self._now_set(to)}."

    def describe(self, to: str) -> None:
        """Make the group's description say how Claude is set, if it doesn't yet."""
        text = description(self.current(to))
        if self.choices.described(to) == text or self._described.get(to) == text:
            return
        self._described[to] = text
        try:
            self.rssignal.describe(to, text)
        except SendFailed as exc:
            log.warning("Couldn't set the description of %s: %s", to, exc)
            return
        self.choices.note_described(to, text)

    # --- a turn -------------------------------------------------------------

    def turn(self, to: str, parts: list[dict], name: str = "", study: bool = False) -> None:
        now = self.clock()
        settings = self.current(to)
        toolbox, status = None, ""
        if study and self.flashcards:
            try:
                status = self.flashcards.prepare()
            except Exception:  # Claude can still answer, and say what its tools say
                log.exception("preparing the flashcards")
            toolbox = self.flashcards.toolbox()
        content = [{"type": "text", "text": heading(now, name, status)}, *parts]
        messages = self.conversations.add_user(to, content, now, setup(settings, toolbox))
        try:
            with Typing(self.rssignal, to, self.typing_every):
                answer: Answer = self.claude.ask(messages, settings, toolbox)
        except ClaudeFailed as exc:
            # The question stays in the conversation: the next message is added
            # to it, and both get answered.
            self.say(to, f"Claude didn't answer: {exc}")
            return

        for model, usage in answer.usages:
            self.ledger.record(model=model, usage=usage, group=to, when=self.clock())
        if answer.refused is not None:
            self.conversations.drop_question(to)
            why = f" ({answer.refused})" if answer.refused else ""
            self.say(to, f"Claude declined to answer that{why}. Try asking differently.")
            return
        self.conversations.add_answer(to, answer.messages, self.clock())

        text = answer.text
        if answer.stop_reason == "max_tokens":
            text += "\n\n(Cut off: the answer was too long.)"
        elif answer.stop_reason == "tool_use":
            text += "\n\n(Stopped: it took too many steps.)"
        media = toolbox.media if toolbox else []
        if text:
            self.say(to, text, styled=True)
        elif not media:
            self.say(to, "(Claude answered with nothing.)")
        for data, kind in media:
            try:
                self.rssignal.send(to, "", attachments=[data])
            except SendFailed as exc:
                log.error("sending a %s to %s: %s", kind, to, exc)
                self.say(to, f"(The card's {kind} couldn't be sent.)")

    def say(self, to: str, text: str, styled: bool = False) -> None:
        """Send ``text``, in pieces if it's long. ``styled`` for Claude's own
        words, where **bold** is meant as bold; not for this bot's lines."""
        for piece in pieces(text):
            try:
                self.rssignal.send(to, piece, styled=styled)
            except SendFailed as exc:
                log.error("sending to %s: %s", to, exc)
                return
