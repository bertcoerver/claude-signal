"""Stand-ins for Claude and rssignal, so no test spends a cent or needs a phone."""

from __future__ import annotations

import threading

from claude_signal.claude import Answer, ClaudeFailed
from claude_signal.rssignal import SendFailed


def answer(text: str = "Hello!", **kw) -> Answer:
    content = kw.pop("content", None)
    if content is None:
        content = [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": text}]
    model = kw.pop("model", "claude-sonnet-5-5")
    return Answer(
        text=text,
        turns=kw.pop("turns", [content] if content else []),
        model=model,
        usages=[(model, kw.pop("usage", {"input_tokens": 100, "output_tokens": 20}))],
        stop_reason=kw.pop("stop_reason", "end_turn"),
        **kw,
    )


class FakeClaude:
    def __init__(self, *answers):
        # Each item: an Answer to return, or an exception to raise. The last
        # one is repeated once the list runs out.
        self.answers = list(answers) or [answer()]
        self.asked: list[list[dict]] = []
        # Set to hold ask() until released, to see what queues up meanwhile.
        self.hold: threading.Event | None = None
        self.started = threading.Event()

    def ask(self, messages):
        self.asked.append(messages)
        self.started.set()
        if self.hold is not None:
            assert self.hold.wait(5), "the test never released Claude"
        item = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(item, Exception):
            raise item
        return item


class FakeRssignal:
    def __init__(self, fail: bool = False):
        self.sent: list[tuple[str, str]] = []
        self.styled: list[bool] = []
        self.typing_calls: list[tuple[str, bool]] = []
        self.fail = fail
        self._lock = threading.Lock()

    def send(self, to, message, styled=False):
        if self.fail:
            raise SendFailed("down")
        with self._lock:
            self.sent.append((to, message))
            self.styled.append(styled)

    def typing(self, to, stop=False):
        with self._lock:
            self.typing_calls.append((to, stop))

    def texts(self) -> list[str]:
        return [m for _, m in self.sent]


__all__ = ["FakeClaude", "FakeRssignal", "answer", "ClaudeFailed"]
