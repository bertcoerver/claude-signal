"""Pieces, the conversation store, the ledger and the settings."""

from __future__ import annotations

import json

import pytest

from claude_signal.conversations import Conversations
from claude_signal.pieces import pieces
from claude_signal.settings import allowed, from_env
from claude_signal.usage import Ledger, price

# --- pieces -------------------------------------------------------------------


def test_a_short_answer_is_one_piece():
    assert pieces("  Hello.  ") == ["Hello."]
    assert pieces("   ") == []


def test_pieces_break_between_paragraphs():
    first, second = "a" * 1500, "b" * 1500
    assert pieces(f"{first}\n\n{second}") == [first, second]


def test_pieces_break_between_sentences_when_there_are_no_paragraphs():
    text = ("This is a sentence. " * 150).strip()
    out = pieces(text)
    assert len(out) > 1
    assert all(len(p.encode()) <= 2000 for p in out)
    assert all(p.endswith(".") for p in out)
    assert " ".join(out) == text


def test_pieces_never_split_a_character():
    text = "🙂" * 1000  # 4 bytes each, no spaces anywhere
    out = pieces(text)
    assert all(len(p.encode()) <= 2000 for p in out)
    assert "".join(out) == text


# --- conversations --------------------------------------------------------------


def _user(text):
    return [{"type": "text", "text": text}]


def _said(text):
    return [{"role": "assistant", "content": _user(text)}]


def test_a_conversation_goes_quiet_after_idle_minutes(tmp_path):
    convs = Conversations(str(tmp_path / "c.json"), idle_minutes=20)
    convs.add_user("g", _user("one"), now=0)
    convs.add_answer("g", _said("answer"), now=10)
    assert len(convs.add_user("g", _user("two"), now=10 + 19 * 60)) == 3
    convs.add_answer("g", _said("answer"), now=10 + 19 * 60)
    assert len(convs.add_user("g", _user("three"), now=10 + 19 * 60 + 21 * 60)) == 1


def test_a_reset_while_claude_answers_drops_the_answer(tmp_path):
    convs = Conversations(str(tmp_path / "c.json"))
    convs.add_user("g", _user("one"), now=0)
    convs.reset("g")
    convs.add_answer("g", _said("late"), now=1)
    assert convs.messages("g") == []


def test_an_unreadable_file_is_set_aside(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{not json")
    convs = Conversations(str(path))
    assert convs.messages("g") == []
    assert (tmp_path / "c.json.broken").exists()


def test_the_file_is_written_whole(tmp_path):
    path = tmp_path / "c.json"
    Conversations(str(path)).add_user("g", _user("ü"), now=5)
    assert json.loads(path.read_text("utf-8"))["g"]["messages"][0]["content"][0]["text"] == "ü"
    assert not (tmp_path / "c.json.new").exists()


# --- the ledger -------------------------------------------------------------------


def test_price_counts_every_kind_of_token():
    usage = {"input_tokens": 1_000_000, "output_tokens": 100_000, "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
    assert price("claude-sonnet-5-5", usage) == pytest.approx(2 + 1 + 0.10 + 2.5)
    assert price("claude-unknown", usage) == price("claude-sonnet-5-5", usage)


def test_the_summary_splits_today_from_the_month(tmp_path):
    from datetime import datetime

    ledger = Ledger(str(tmp_path / "u.jsonl"))
    now = datetime(2026, 12, 21, 15, 0).timestamp()
    earlier = datetime(2026, 12, 3, 9, 0).timestamp()
    last_month = datetime(2026, 11, 30, 9, 0).timestamp()
    for when in (now, earlier, last_month):
        ledger.record(model="claude-sonnet-5-5", usage={"input_tokens": 500_000, "output_tokens": 1000}, when=when)
    with open(ledger.path, "a") as f:
        f.write('{"cut short\n')
    today, month, _ = ledger.summary(now).splitlines()
    assert today == "Today: $1.01, 1 answer, 500.0k tokens in, 1.0k out"
    assert month == "This month: $2.02, 2 answers, 1000.0k tokens in, 2.0k out"


def test_an_empty_ledger(tmp_path):
    assert Ledger(str(tmp_path / "u.jsonl")).summary().startswith("Today: nothing yet\nThis month: nothing yet")


# --- settings -----------------------------------------------------------------------


def test_settings_from_the_environment():
    s = from_env({
        "CLAUDE_SIGNAL_RSSIGNAL_URL": "http://rssignal:8099/",
        "CLAUDE_SIGNAL_ALLOWED_SENDERS": "+31 6 0000 0001, +31600000002",
        "CLAUDE_SIGNAL_EFFORT": "Medium",
        "CLAUDE_SIGNAL_IDLE_MINUTES": "30",
    })
    assert s.rssignal_url == "http://rssignal:8099"
    assert s.effort == "medium" and s.idle_minutes == 30 and s.model == "claude-sonnet-5-5"
    assert allowed(s, "+31600000001") and allowed(s, "+31600000002")
    assert not allowed(s, "+31600000003") and not allowed(s, "")


def test_a_wrong_effort_is_refused():
    with pytest.raises(ValueError):
        from_env({"CLAUDE_SIGNAL_EFFORT": "huge"})


def test_a_conversation_from_another_setup_starts_over(tmp_path):
    path = str(tmp_path / "c.json")
    Conversations(path, setup="sonnet|web=0").add_user("g", _user("one"), now=0)
    assert len(Conversations(path, setup="sonnet|web=0").add_user("g", _user("two"), now=1)) == 1  # same turn, merged
    assert Conversations(path, setup="sonnet|web=1").add_user("g", _user("three"), now=2)[0]["content"] == _user("three")


def test_searches_are_counted_and_priced(tmp_path):
    ledger = Ledger(str(tmp_path / "u.jsonl"))
    line = ledger.record(model="claude-sonnet-5-5", usage={"server_tool_use": {"web_search_requests": 3}})
    assert line["web_searches"] == 3 and line["cost"] == pytest.approx(0.03)
    assert ", 3 web searches" in ledger.summary().splitlines()[0]


def test_the_web_can_be_turned_off():
    assert from_env({}).web is True
    assert from_env({"CLAUDE_SIGNAL_WEB": "false"}).web is False


def test_the_flashcards_group_from_the_environment():
    assert (from_env({}).flashcards_group, from_env({}).flashcards_dir) == ("Flashcards", "/share/flashcards")
    s = from_env({"CLAUDE_SIGNAL_FLASHCARDS_GROUP": "Leren", "CLAUDE_SIGNAL_FLASHCARDS_DIR": "/media/cards"})
    assert (s.flashcards_group, s.flashcards_dir) == ("Leren", "/media/cards")
    assert from_env({"CLAUDE_SIGNAL_FLASHCARDS_GROUP": ""}).flashcards_group == ""
