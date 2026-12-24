"""The Flashcards group: its tools, its files, and the bot answering there."""

from __future__ import annotations

import base64
import doctest
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from claude_signal import flashcards as flashcards_module
from claude_signal.bot import Bot
from claude_signal.claude import Answer
from claude_signal.conversations import Conversations
from claude_signal.flashcards import TOOLS, Flashcards, Toolbox, in_a_row, when
from claude_signal.study import Study
from claude_signal.usage import Ledger

from .fakes import FakeClaude, FakeRssignal, answer

NOW = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
UTC = timezone.utc
GROUP = "group:FlAsH="


def card(deck, question, answer, **more):
    return {"DECK": deck, "QUESTION": question, "ANSWER": answer, **more}


BIRDS = [
    card("birds.dutch_to_french", 'What\'s the french name for "Merel"?', "Merle noir", SHORT_QUESTION="Merel"),
    card("birds.sound_to_french", '<SOUND="birds/b1.mp3/sound.mp3">Which bird is this?', "Merle noir"),
    card("birds.photo_to_french", '<IMAGE="birds/b1.jpg/image.jpg">Which bird is this?', "Merle noir"),
]


@pytest.fixture
def folder(tmp_path):
    raw = tmp_path / "flashcards" / "decks" / "birds" / "raw"
    raw.mkdir(parents=True)
    for deck in {c["DECK"] for c in BIRDS}:
        (raw / f"{deck}.json").write_text(json.dumps([c for c in BIRDS if c["DECK"] == deck]))
    content = tmp_path / "flashcards" / "content" / "birds"
    (content / "b1.mp3").mkdir(parents=True)
    (content / "b1.mp3" / "sound.mp3").write_bytes(b"ID3 a song")
    (tmp_path / "secret.txt").write_text("nope")
    return tmp_path / "flashcards"


@pytest.fixture
def cards(folder, tmp_path):
    found = Flashcards(Study(tmp_path / "study.db"), folder, "Flashcards", UTC, clock=lambda: NOW)
    found.refresh()
    return found


def tool(box, name, **given):
    text, error = box.run(name, given)
    assert not error, text
    return json.loads(text)


def test_doctests():
    assert doctest.testmod(flashcards_module).failed == 0


def test_the_tools_are_well_formed():
    for t in TOOLS:
        assert set(t) == {"name", "description", "input_schema"}
        assert set(t["input_schema"]["required"]) <= set(t["input_schema"]["properties"])
        assert hasattr(Toolbox, f"_{t['name']}")


def test_when():
    assert when(NOW + timedelta(minutes=15), NOW, UTC) == "2026-12-22 08:15 (in 15 minutes)"
    assert when(NOW - timedelta(hours=5), NOW, UTC) == "2026-12-22 03:00 (5 hours ago)"
    assert when(NOW, NOW, UTC) == "2026-12-22 08:00 (now)"
    assert when(None, NOW) is None


def test_days_in_a_row():
    today = NOW.date()
    days = [today - timedelta(days=n) for n in (1, 2, 3, 5)]
    assert in_a_row(days, today) == 3  # not yet today: up to yesterday
    assert in_a_row(days + [today], today) == 4
    assert in_a_row([today - timedelta(days=2)], today) == 0


# --- the files ---------------------------------------------------------------------

def test_decks_are_loaded_again_only_when_a_file_changed(cards, folder):
    assert cards.refresh() is None
    path = folder / "decks" / "birds" / "raw" / "birds.dutch_to_french.json"
    data = json.loads(path.read_text())
    data.append(card("birds.dutch_to_french", 'What\'s the french name for "Roodborst"?', "Rouge-gorge"))
    path.write_text(json.dumps(data))
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000_000))
    loaded = cards.refresh()
    assert (loaded.added, loaded.unchanged) == (1, 3)


def test_no_decks_yet(tmp_path):
    found = Flashcards(Study(tmp_path / "study.db"), tmp_path / "nothing", clock=lambda: NOW)
    assert found.refresh().added == 0
    assert found.prepare() == "0 cards due"


def test_prepare_brings_in_the_new_cards(cards):
    assert cards.prepare() == "0 cards due"
    cards.study.set_rules("birds", {"new_per_day": 2})
    assert cards.prepare() == "2 cards due"


def test_the_group_is_known_by_name(cards):
    assert cards.is_for("Flashcards") and cards.is_for(" flashcards ")
    assert not cards.is_for("Claude") and not cards.is_for(None)
    assert not Flashcards(cards.study, group="").is_for("")


# --- the tools ---------------------------------------------------------------------

def test_asking_a_card(cards):
    cards.study.introduce("birds", 3, NOW)
    box = cards.toolbox()
    due = tool(box, "due_cards")
    assert due["due"] == 3
    assert {c["kind"] for c in due["cards"]} == {"text", "sound", "picture"}

    sound = next(c for c in due["cards"] if c["kind"] == "sound")
    shown = tool(box, "show_card", card_id=sound["id"])
    assert shown["question"] == "Which bird is this?" and shown["answer"] == "Merle noir"
    [(data, kind)] = box.media
    assert kind == "sound"
    assert data.startswith("data:audio/mpeg;filename=sound.mp3;base64,")
    assert base64.b64decode(data.split(",", 1)[1]) == b"ID3 a song"

    recorded = tool(box, "record_answer", card_id=sound["id"], rating=1, response="a thrush?")
    assert recorded["rating"] == "wrong" and recorded["next_due"].endswith("(in 15 minutes)")
    assert recorded["still_due"] == 2


def test_a_missing_picture_is_said(cards):
    cards.study.introduce("birds.photo_to_french", 1, NOW)
    box = cards.toolbox()
    [photo] = tool(box, "due_cards")["cards"]
    shown = tool(box, "show_card", card_id=photo["id"])
    assert "birds/b1.jpg/image.jpg" in shown["media_missing"]
    assert box.media == []


def test_media_stays_in_the_content_folder(cards):
    assert cards.toolbox()._media("../../secret.txt") is None
    assert cards.toolbox()._media("birds/b1.mp3/sound.mp3") is not None


def test_rules_and_changes(cards):
    box = cards.toolbox()
    tool(box, "set_rules", scope="birds.sound_to_french", changes={"new_per_day": 1, "max_learning": 3},
         reason="sounds are hard")
    rules = tool(box, "get_rules", scope="birds.sound_to_french")
    assert rules["follows"]["new_per_day"] == 1
    assert rules["set_by"] == {"birds.sound_to_french": {"max_learning": 3, "new_per_day": 1}}
    overview = tool(box, "study_overview")
    assert overview["new_cards_a_day"] == {
        "birds.sound_to_french": {"new_per_day": 1, "max_learning": 3, "new_order": {"birds.sound_to_french": "file"},
                                  "decks": ["birds.sound_to_french"]}}
    assert [c["reason"] for c in tool(box, "recent_changes")] == ["sounds are hard"]

    tool(box, "set_rules", scope="birds", changes={"new_order": "random"}, reason="not alphabetically")
    assert tool(box, "get_rules", scope="birds.photo_to_french")["follows"]["new_order"] == "random"

    text, error = box.run("set_rules", {"scope": "birdz", "changes": {"new_per_day": 1}, "reason": "x"})
    assert error and "birdz" in text


def test_introducing_and_adjusting(cards):
    box = cards.toolbox()
    [introduced] = tool(box, "introduce_cards", scope="birds.dutch_to_french", count=1, reason="one more")["introduced"]
    assert introduced["question"] == "Merel" and introduced["new"]

    adjusted = tool(box, "adjust_card", card_id=introduced["id"], due_in_days=2, note="looks like a thrush",
                    reason="hard one")
    assert adjusted["note"] == "looks like a thrush" and adjusted["due"].endswith("(in 2 days)")
    history = tool(box, "card_history", card_id=introduced["id"])
    assert history["changes"][0]["reason"] == "hard one"
    assert [c["id"] for c in tool(box, "find_cards", text="merel")] == [introduced["id"]]


def test_hardest_and_overview(cards):
    cards.study.introduce("birds", 3, NOW)
    box = cards.toolbox()
    ids = [c["id"] for c in tool(box, "due_cards")["cards"]]
    tool(box, "record_answer", card_id=ids[0], rating=1)
    tool(box, "record_answer", card_id=ids[1], rating=3)
    hardest = tool(box, "hardest_cards")
    assert [h["id"] for h in hardest] == [ids[0]]
    total = tool(box, "study_overview", scope="birds")["total"]
    assert total["answers"] == {"wrong": 1, "hard": 0, "good": 1, "easy": 0}
    assert total["days_studied_in_a_row"] == 1


@pytest.mark.parametrize("name, given, said", [
    ("nope", {}, "no tool"),
    ("show_card", {"card_id": "nope"}, "no card"),
    ("show_card", {}, "Wrong input"),
    ("record_answer", {"card_id": "nope", "rating": 3}, "no card"),
])
def test_tool_mistakes_are_errors(cards, name, given, said):
    text, error = cards.toolbox().run(name, given)
    assert error and said in text


# --- the bot -------------------------------------------------------------------------

def message(text, group="Flashcards"):
    return {"text": text, "from": "+31600000001", "from_name": "Sam", "to": GROUP, "group": group}


@pytest.fixture
def bot(cards, tmp_path):
    claude, rssignal = FakeClaude(), FakeRssignal()
    made = Bot(
        claude=claude, rssignal=rssignal,
        conversations=Conversations(str(tmp_path / "conversations.json"), idle_minutes=20),
        ledger=Ledger(str(tmp_path / "usage.jsonl")), flashcards=cards, clock=lambda: NOW.timestamp(),
        typing_every=0.01,
    )
    return made, claude, rssignal


def test_the_flashcards_group_gets_the_tools(bot, cards):
    made, claude, rssignal = bot
    cards.study.set_rules("birds.sound_to_french", {"new_per_day": 1})

    def study(messages, settings, toolbox):
        [due] = json.loads(toolbox.run("due_cards", {})[0])["cards"]
        toolbox.run("show_card", {"card_id": due["id"]})
        return answer("Which bird is this?")

    claude.answers = [study]
    made.handle(GROUP, [message("go")])
    assert claude.toolboxes[0] is not None
    first_line = claude.asked[0][-1]["content"][0]["text"]
    assert first_line.endswith("· Sam · 1 card due]")
    # The question, then its sound.
    assert rssignal.sent[0] == (GROUP, "Which bird is this?")
    assert rssignal.sent[1] == (GROUP, "")
    [(to, [data])] = rssignal.attachments
    assert to == GROUP and data.startswith("data:audio/mpeg")


def test_other_groups_get_no_tools(bot):
    made, claude, _ = bot
    made.handle("group:other=", [message("hi", group="Claude")])
    assert claude.toolboxes == [None]
    assert "due]" not in claude.asked[0][-1]["content"][0]["text"]


def test_the_tool_messages_are_kept(bot):
    made, claude, _ = bot
    use = {"type": "tool_use", "id": "toolu_1", "name": "due_cards", "input": {}}
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "{}"}
    claude.answers = [
        Answer(text="Nothing due.", model="m", stop_reason="end_turn", messages=[
            {"role": "assistant", "content": [use]},
            {"role": "user", "content": [result]},
            {"role": "assistant", "content": [{"type": "text", "text": "Nothing due."}]},
        ]),
        answer("ok"),
    ]
    made.handle(GROUP, [message("go")])
    made.handle(GROUP, [message("thanks")])
    assert [m["role"] for m in claude.asked[1]] == ["user", "assistant", "user", "assistant", "user"]
