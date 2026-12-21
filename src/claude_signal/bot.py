"""From a message in the group to Claude's answer there.

Each group (each ``to``) has a queue and a thread working through it, so a
group's messages are answered in order and one group's slow answer doesn't hold
up another's. Messages that arrive while Claude is still answering wait in the
queue, and are then taken together as one turn: three quick messages get one
answer, not three.

Two commands are the bot's own, at the start of a message:

``/new``
    Forget the conversation now. Anything after it starts the new one.
``/cost``
    What the answers cost today and this month (see :mod:`.usage`).

Anything else, a ``/word`` included, goes to Claude as written.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
import time
from datetime import datetime

from .claude import Answer, ClaudeFailed
from .conversations import Conversations
from .pieces import pieces
from .rssignal import SendFailed
from .usage import Ledger

log = logging.getLogger(__name__)

# Signal stops showing "typing…" after about 15 seconds unless told again.
TYPING_EVERY = 10

_COMMAND = re.compile(r"^/(new|cost)\b\s*(.*)$", re.IGNORECASE | re.DOTALL)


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


def heading(when: float, name: str) -> str:
    stamp = datetime.fromtimestamp(when).astimezone().strftime("%A %d %B %Y, %H:%M")
    return f"[{stamp} · {name}]" if name else f"[{stamp}]"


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
            log.debug("typing: %s", exc)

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
    def __init__(self, *, claude, rssignal, conversations: Conversations, ledger: Ledger, clock=time.time, typing_every: float = TYPING_EVERY):
        self.claude = claude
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
        for message in batch:
            name = name or str(message.get("from_name") or "")
            cmd, rest = command(str(message.get("text") or ""))
            if cmd and parts:
                self.turn(to, parts, name)  # what came before the command first
                parts = []
            if cmd == "new":
                self.conversations.reset(to)
                log.info("%s: new conversation", to)
                if not rest and not message.get("attachments"):
                    self.say(to, "New conversation.")
            elif cmd == "cost":
                self.say(to, self.ledger.summary(self.clock()))
                continue
            parts.extend(attachments(message.get("attachments")))
            if rest:
                parts.append({"type": "text", "text": rest})
        if parts:
            self.turn(to, parts, name)

    def turn(self, to: str, parts: list[dict], name: str = "") -> None:
        now = self.clock()
        content = [{"type": "text", "text": heading(now, name)}, *parts]
        messages = self.conversations.add_user(to, content, now)
        try:
            with Typing(self.rssignal, to, self.typing_every):
                answer: Answer = self.claude.ask(messages)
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
        self.conversations.add_answer(to, answer.turns, self.clock())

        text = answer.text
        if answer.stop_reason == "max_tokens":
            text += "\n\n(Cut off: the answer was too long.)"
        if text:
            self.say(to, text, styled=True)
        else:
            self.say(to, "(Claude answered with nothing.)")

    def say(self, to: str, text: str, styled: bool = False) -> None:
        """Send ``text``, in pieces if it's long. ``styled`` for Claude's own
        words, where **bold** is meant as bold; not for this bot's lines."""
        for piece in pieces(text):
            try:
                self.rssignal.send(to, piece, styled=styled)
            except SendFailed as exc:
                log.error("sending to %s: %s", to, exc)
                return
