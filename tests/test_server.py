"""``POST /message`` over a real socket."""

from __future__ import annotations

import json
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from claude_signal.server import make_server
from claude_signal.settings import Settings


class FakeBot:
    def __init__(self):
        self.received = []

    def receive(self, message):
        self.received.append(message)


@pytest.fixture
def served():
    bot = FakeBot()
    settings = Settings(token="s3cret", allowed_senders=frozenset({"+31600000001"}))
    server = make_server(bot, settings, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield bot, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def post(url, body, token="s3cret"):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    try:
        with urlopen(Request(url + "/message", data=data, headers=headers, method="POST"), timeout=5) as r:
            return r.status
    except HTTPError as exc:
        return exc.code


MESSAGE = {"text": " Hi ", "from": "+31600000001", "from_name": "Sam", "to": "group:AbC=", "group": "Claude", "timestamp": 1}


def test_a_message_is_queued(served):
    bot, url = served
    assert post(url, MESSAGE) == 202
    assert bot.received == [{**MESSAGE, "text": "Hi"}]


@pytest.mark.parametrize("token", ["", "wrong"])
def test_the_token_is_needed(served, token):
    bot, url = served
    assert post(url, MESSAGE, token=token) == 401
    assert bot.received == []


def test_a_sender_who_is_not_allowed_is_ignored(served):
    bot, url = served
    assert post(url, {**MESSAGE, "from": "+31600000009"}) == 403
    assert bot.received == []


@pytest.mark.parametrize("body", [b"{not json", b"[1]", json.dumps({**MESSAGE, "text": "  "}).encode(), json.dumps({**MESSAGE, "to": ""}).encode()])
def test_what_is_not_a_message_is_refused(served, body):
    bot, url = served
    assert post(url, body) == 400
    assert bot.received == []


def test_a_photo_without_text_is_a_message(served):
    bot, url = served
    body = {**MESSAGE, "text": "", "attachments": [{"content_type": "image/jpeg", "data": "/9j/2Q=="}]}
    assert post(url, body) == 202
    assert bot.received[0]["attachments"][0]["data"] == "/9j/2Q=="


def test_a_message_with_a_phone_photo_fits(served):
    bot, url = served
    body = {**MESSAGE, "attachments": [{"content_type": "image/jpeg", "data": "A" * (5 * 1024 * 1024)}]}
    assert post(url, body) == 202
    assert len(bot.received) == 1


def test_too_large_a_message_is_refused(served, monkeypatch):
    from claude_signal import server

    monkeypatch.setattr(server, "MAX_BODY", 1000)
    bot, url = served
    assert post(url, {**MESSAGE, "text": "x" * 2000}) == 413
    assert bot.received == []


def test_health(served):
    _, url = served
    with urlopen(url + "/", timeout=5) as r:
        assert json.load(r)["ok"] is True


def test_build_sets_up_the_flashcards_group(tmp_path):
    from claude_signal.server import build

    from .fakes import FakeClaude, FakeRssignal

    raw = tmp_path / "flashcards" / "decks" / "vocabulary" / "raw"
    raw.mkdir(parents=True)
    (raw / "vocabulary.x.json").write_text('[{"DECK": "vocabulary.x", "QUESTION": "q", "ANSWER": "a"}]')
    settings = Settings(data_dir=str(tmp_path / "data"), flashcards_dir=str(tmp_path / "flashcards"))
    bot = build(settings, claude=FakeClaude(), rssignal=FakeRssignal())
    assert bot.flashcards.is_for("Flashcards")
    assert bot.flashcards.study.decks() == ["vocabulary.x"]
    assert (tmp_path / "data" / "study.db").exists()
    assert build(Settings(data_dir=str(tmp_path / "d2"), flashcards_group=""), claude=FakeClaude(),
                 rssignal=FakeRssignal()).flashcards is None


def test_the_study_command(tmp_path, capsys):
    from claude_signal.server import main

    raw = tmp_path / "decks" / "vocabulary" / "raw"
    raw.mkdir(parents=True)
    (raw / "vocabulary.x.json").write_text('[{"DECK": "vocabulary.x", "QUESTION": "q", "ANSWER": "a"}]')
    db = str(tmp_path / "study.db")
    assert main(["study", "--db", db, "load", str(tmp_path / "decks")]) == 0
    assert main(["study", "--db", db, "summary"]) == 0
    assert "vocabulary.x" in capsys.readouterr().out
