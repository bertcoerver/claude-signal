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
        messages=kw.pop("messages", [{"role": "assistant", "content": content}] if content else []),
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
        self.settings_used: list = []
        self.toolboxes: list = []
        # Model ids check_model() says the API knows.
        self.known = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"}
        # Set to hold ask() until released, to see what queues up meanwhile.
        self.hold: threading.Event | None = None
        self.started = threading.Event()

    def ask(self, messages, settings=None, toolbox=None):
        self.asked.append(messages)
        self.settings_used.append(settings)
        self.toolboxes.append(toolbox)
        self.started.set()
        if self.hold is not None:
            assert self.hold.wait(5), "the test never released Claude"
        item = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(item, Exception):
            raise item
        if callable(item):  # plays Claude: calls the tools, then answers
            return item(messages, settings, toolbox)
        return item


    def check_model(self, model):
        return "" if model in self.known else f"there's no model called {model}"


class FakeRssignal:
    def __init__(self, fail: bool = False):
        self.sent: list[tuple[str, str]] = []
        self.attachments: list[tuple[str, list[str]]] = []
        self.styled: list[bool] = []
        self.typing_calls: list[tuple[str, bool]] = []
        self.fail = fail
        self.fail_typing = False
        self.fail_describe = False
        self.descriptions: list[tuple[str, str]] = []
        self._lock = threading.Lock()

    def send(self, to, message, styled=False, attachments=None):
        if self.fail:
            raise SendFailed("down")
        with self._lock:
            if attachments:
                self.attachments.append((to, attachments))
            self.sent.append((to, message))
            self.styled.append(styled)

    def describe(self, to, description):
        if self.fail_describe:
            raise SendFailed("/api/group: 404")
        with self._lock:
            self.descriptions.append((to, description))

    def typing(self, to, stop=False):
        if self.fail_typing:
            raise SendFailed("/api/typing: 502 Failed to send message")
        with self._lock:
            self.typing_calls.append((to, stop))

    def texts(self) -> list[str]:
        return [m for _, m in self.sent]


__all__ = ["FakeClaude", "FakeRssignal", "answer", "ClaudeFailed"]
