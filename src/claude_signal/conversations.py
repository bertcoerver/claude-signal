"""One conversation per group, kept on disk so a restart forgets nothing.

A conversation is the ``messages`` list the API takes, plus when it was last
used. After ``idle_minutes`` without a message it is dropped, and the next
message starts a new one. That is the whole of the compaction: the group's
messages disappear after as long, and a chat on a phone gets nowhere near the
context window in 20 minutes.

Claude's answers are kept as the whole ``content`` the API returned (thinking
blocks and tool calls included, with the tool results), not only their text:
the next request sends them back unchanged, which is what the API asks for.

Everything is in one JSON file, rewritten whole after each change (to a new
file that then replaces the old one, so a power cut leaves the old or the new
and never half of one).
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time


class Conversations:
    def __init__(self, path: str, idle_minutes: float = 20, setup: str = ""):
        self.path = path
        self.idle_seconds = idle_minutes * 60
        # What conversations are started with (model, tools); one started with
        # anything else is dropped rather than continued.
        self.setup = setup
        self._lock = threading.Lock()
        self._all: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                found = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError:
            # Unreadable: start over rather than refuse to start.
            os.replace(self.path, self.path + ".broken")
            return {}
        return found if isinstance(found, dict) else {}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        new = self.path + ".new"
        with open(new, "w", encoding="utf-8") as f:
            json.dump(self._all, f, ensure_ascii=False)
        os.replace(new, self.path)

    def _current(self, key: str, now: float, setup: str) -> dict:
        found = self._all.get(key)
        if found and (now - found.get("last", 0) > self.idle_seconds or found.get("setup", "") != setup):
            found = None
        if not found:
            found = {"messages": [], "last": now, "setup": setup}
            self._all[key] = found
        return found

    def add_user(self, key: str, content: list[dict], now: float | None = None, setup: str | None = None) -> list[dict]:
        """Add what was written to the conversation; return the messages to send.

        A conversation that went quiet too long is started over first. If it
        ends in a user turn already, because the last request failed, this is
        added to that turn: the API wants user and assistant turns to take
        turns, and the earlier question is still worth answering. ``setup``
        is what the group's model and tools are now (the default: the one given
        at the start); a conversation started with another is started over.
        """
        now = time.time() if now is None else now
        with self._lock:
            conv = self._current(key, now, self.setup if setup is None else setup)
            msgs = conv["messages"]
            if msgs and msgs[-1]["role"] == "user":
                msgs[-1]["content"].extend(content)
            else:
                msgs.append({"role": "user", "content": list(content)})
            conv["last"] = now
            self._save()
            return copy.deepcopy(msgs)

    def add_answer(self, key: str, messages: list[dict], now: float | None = None) -> None:
        """Add Claude's answer: the messages it took, as :class:`.claude.Answer`
        gives them (an assistant message per response, and the tool results
        between them)."""
        now = time.time() if now is None else now
        with self._lock:
            conv = self._all.get(key)
            if not conv or not conv["messages"] or conv["messages"][-1]["role"] != "user":
                return  # reset while Claude was answering
            conv["messages"].extend(copy.deepcopy(m) for m in messages if m.get("content"))
            conv["last"] = now
            self._save()

    def drop_question(self, key: str) -> None:
        """Take the last user turn away: Claude declined it, and asking again won't help."""
        with self._lock:
            conv = self._all.get(key)
            if conv and conv["messages"] and conv["messages"][-1]["role"] == "user":
                conv["messages"].pop()
                self._save()

    def reset(self, key: str) -> None:
        with self._lock:
            if self._all.pop(key, None) is not None:
                self._save()

    def messages(self, key: str) -> list[dict]:
        with self._lock:
            conv = self._all.get(key)
            return copy.deepcopy(conv["messages"]) if conv else []
