"""Tests for the study database."""

from __future__ import annotations

import doctest
import json
import random
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from claude_signal import study
from claude_signal.study import Rules, Study, schedule

NOW = datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc)
UTC = timezone.utc


def cards(*terms, deck="vocabulary.english_to_french", version=1):
    """Cards as in the deck files."""
    result = []
    for term in terms:
        question = f'What\'s the french translation for "{term}"?'
        result.append({
            "ID": str(uuid.uuid5(study.ID_NAMESPACE, f"{deck}\n{question}")), "DECK": deck, "VERSION": version,
            "QUESTION": question, "ANSWER": term.upper(), "SHORT_QUESTION": term,
            "SOURCE_LANGUAGE": "english", "TARGET_LANGUAGE": "french",
        })
    return result


def save_deck(cards, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cards), encoding="utf-8")


def terms(cards):
    return [card.short_question for card in cards]


@pytest.fixture
def db(tmp_path):
    return Study(tmp_path / "study.db")


def test_doctests():
    assert doctest.testmod(study).failed == 0


# Scheduling -------------------------------------------------------------------

@pytest.mark.parametrize("rating, before, after", [
    # The default rules.
    (1, (2.5, 4, 20.0), (2.3, 0, 15 / 1440)),
    (2, (2.5, 4, 20.0), (2.35, 0, 24.0)),
    (3, (2.5, 4, 20.0), (2.5, 5, 50.0)),
    (4, (2.5, 4, 20.0), (2.65, 5, 65.0)),
    (2, (2.5, 0, 0.0), (2.35, 0, 1.0)),
    (4, (2.5, 0, 0.0), (2.65, 1, 1.0)),
    (1, (1.4, 2, 3.0), (1.3, 0, 15 / 1440)),
    (4, (3.9, 2, 3.0), (4.0, 3, 15.21)),
])
def test_schedule(rating, before, after):
    progress = schedule(*before, rating)
    assert (progress.ease, progress.reps, round(progress.interval, 6)) == (after[0], after[1], round(after[2], 6))


def test_schedule_follows_the_rules():
    rules = Rules(retry_minutes=60, hard_factor=1.0, max_interval=30, easy_ease=0.3)
    assert schedule(2.5, 0, 0, 1, rules).interval == 1 / 24
    assert schedule(2.5, 3, 10, 2, rules).interval == 10
    assert schedule(2.5, 3, 20, 4, rules) == study.Progress(2.8, 4, 30.0)


def test_schedule_refuses_other_ratings():
    with pytest.raises(ValueError):
        schedule(2.5, 0, 0, 5)


# Loading ----------------------------------------------------------------------

def test_load_keeps_progress(db):
    assert db.load(cards("a", "b"), NOW).added == 2
    [card] = db.introduce("vocabulary", 1, NOW)
    db.answer(card.id, 3, NOW)

    changed = cards("a", "b", "c")
    changed[0]["ANSWER"] = "AA"
    loaded = db.load(changed, NOW)
    assert (loaded.added, loaded.updated, loaded.unchanged) == (1, 1, 1)

    again = db.card(card.id)
    assert again.answer == "AA"
    assert (again.reps, again.interval) == (1, 1.0)


def test_load_files(db, tmp_path):
    save_deck(cards("a", "b"), tmp_path / "decks" / "vocabulary" / "raw" / "vocabulary.english_to_french.json")
    save_deck(cards("x", deck="birds.french_to_dutch"), tmp_path / "decks" / "birds" / "raw" / "birds.french_to_dutch.json")
    assert db.load_files(tmp_path / "decks", NOW).added == 3
    assert db.load_files(tmp_path / "decks", NOW).unchanged == 3
    assert db.decks() == ["birds.french_to_dutch", "vocabulary.english_to_french"]


# Rules ------------------------------------------------------------------------

def test_rules_come_from_the_most_specific_scope(db):
    db.load(cards("a", deck="birds.sound_to_french") + cards("b", deck="birds.french_to_dutch"), NOW)
    db.set_rules("", {"retry_minutes": 10, "new_per_day": 5}, "everywhere")
    db.set_rules("birds", {"retry_minutes": 30}, "birds are hard")
    db.set_rules("birds.sound_to_french", {"new_per_day": 1, "hard_factor": "1.0"}, "sounds are harder")

    sounds = db.rules("birds.sound_to_french")
    assert (sounds.retry_minutes, sounds.new_per_day, sounds.hard_factor) == (30, 1, 1.0)
    assert (db.rules("birds.french_to_dutch").retry_minutes, db.rules("birds.french_to_dutch").new_per_day) == (30, 5)
    assert db.rules("vocabulary.x").retry_minutes == 10
    assert db.rules().easy_bonus == Rules().easy_bonus

    db.set_rules("birds", {"retry_minutes": None}, "back to normal")
    assert db.rules("birds.sound_to_french").retry_minutes == 10
    assert "birds" not in db.settings()
    assert [c.reason for c in db.changes()] == ["back to normal", "sounds are harder", "birds are hard", "everywhere"]
    assert db.changes(target="rules birds")[0].change == {"retry_minutes": None}


@pytest.mark.parametrize("scope, changes", [
    ("birdz", {"new_per_day": 1}),
    ("birds", {"new_cards": 1}),
    ("birds", {"new_per_day": 2.5}),
    ("birds", {"new_per_day": -1}),
    ("birds", {"hard_factor": "lots"}),
])
def test_set_rules_refuses_mistakes(db, scope, changes):
    db.load(cards("a", deck="birds.sound_to_french"), NOW)
    with pytest.raises(ValueError):
        db.set_rules(scope, changes)
    assert db.settings() == {} and db.changes() == []


def test_answers_follow_the_rules_of_their_deck(db):
    db.load(cards("a", deck="birds.sound_to_french"), NOW)
    db.set_rules("birds", {"retry_minutes": 60})
    [card] = db.introduce("birds", 1, NOW)
    assert db.answer(card.id, 1, NOW).due == NOW + timedelta(hours=1)


def test_start_ease(db):
    db.load(cards("a", deck="birds.sound_to_french"), NOW)
    db.set_rules("birds", {"start_ease": 1.8})
    [card] = db.introduce("birds", 1, NOW)
    assert card.ease == 1.8


# New cards --------------------------------------------------------------------

def test_no_new_cards_without_a_plan(db):
    db.load(cards("a", "b"), NOW)
    assert db.introduce_new(NOW) == []
    assert db.plans() == {}


def test_new_cards_a_day(db):
    db.load(cards("a", "b", "c", "d", "e"), NOW)
    db.set_rules("vocabulary", {"new_per_day": 2})
    assert terms(db.introduce_new(NOW, UTC)) == ["a", "b"]
    assert db.introduce_new(NOW + timedelta(hours=3), UTC) == []
    assert terms(db.introduce_new(NOW + timedelta(days=1), UTC)) == ["c", "d"]


def test_the_day_starts_in_the_given_zone(db):
    db.load(cards("a", "b", "c"), NOW)
    db.set_rules("vocabulary", {"new_per_day": 1})
    late = datetime(2026, 12, 21, 22, 30, tzinfo=UTC)  # 23:30 in Paris
    db.introduce_new(late, UTC)
    paris = timezone(timedelta(hours=1))
    assert terms(db.introduce_new(late + timedelta(hours=1), paris)) == ["b"]  # 00:30, a new day in Paris
    assert db.introduce_new(late + timedelta(hours=1), UTC) == []  # still the same day in UTC


def test_learning_cards_hold_new_ones_back(db):
    db.load(cards("a", "b", "c", "d"), NOW)
    db.set_rules("vocabulary", {"new_per_day": 10, "max_learning": 2})
    first = db.introduce_new(NOW, UTC)
    assert terms(first) == ["a", "b"]
    assert db.introduce_new(NOW, UTC) == []

    db.answer(first[0].id, 3, NOW)  # learned
    db.answer(first[1].id, 1, NOW)  # still learning
    assert terms(db.introduce_new(NOW, UTC)) == ["c"]


def test_a_scope_shares_its_new_cards_between_its_decks(db):
    for deck in ("birds.dutch_to_french", "birds.french_to_dutch", "birds.sound_to_french"):
        db.load(cards("x", "y", deck=deck), NOW)
    db.set_rules("birds", {"new_per_day": 4, "max_learning": 0})
    db.set_rules("birds.sound_to_french", {"new_per_day": 1})
    assert db.plans() == {
        "birds": ["birds.dutch_to_french", "birds.french_to_dutch"],
        "birds.sound_to_french": ["birds.sound_to_french"],
    }
    introduced = db.introduce_new(NOW, UTC)
    # Taking turns between the decks: the first card of each, then the second.
    assert [(c.deck, c.short_question) for c in introduced] == [
        ("birds.dutch_to_french", "x"), ("birds.french_to_dutch", "x"),
        ("birds.dutch_to_french", "y"), ("birds.french_to_dutch", "y"),
        ("birds.sound_to_french", "x"),
    ]


def test_new_cards_come_by_version_then_place(db, tmp_path):
    path = tmp_path / "raw" / "vocabulary.english_to_french.json"
    save_deck(cards("c", version=2) + cards("b", "a"), path)
    db.load_files(path, NOW)
    assert terms(db.introduce("vocabulary.english_to_french", 2, NOW, "an extra")) == ["b", "a"]
    assert terms(db.introduce("vocabulary", 5, NOW)) == ["c"]
    assert db.introduce("vocabulary", 5, NOW) == []
    assert db.changes()[-1].reason == "an extra"


# Studying ---------------------------------------------------------------------

def test_due_and_answer(db):
    db.load(cards("a", "b", "c"), NOW)
    assert db.due(NOW) == []
    db.introduce("vocabulary", 2, NOW - timedelta(hours=1))
    due = db.due(NOW)
    assert terms(due) == ["a", "b"]

    after = db.answer(due[0].id, 1, NOW, response="nope")
    assert after.due == NOW + timedelta(minutes=15)
    assert terms(db.due(NOW)) == ["b"]
    assert terms(db.due(NOW + timedelta(minutes=20))) == ["b", "a"]

    db.answer(due[1].id, 4, NOW)
    assert db.next_due(NOW) == NOW + timedelta(minutes=15)
    stats = db.stats("vocabulary", NOW)
    assert (stats.cards, stats.new, stats.learning, stats.due, stats.introduced) == (3, 1, 1, 0, 2)
    assert stats.answers == {"wrong": 1, "hard": 0, "good": 0, "easy": 1}
    assert db.answers(due[0].id) == [(NOW, 1, "nope")]
    assert db.reviewed_days(UTC) == [NOW.date()]


def test_answer_unknown_card(db):
    with pytest.raises(KeyError):
        db.answer("nope", 3, NOW)


def test_due_by_scope(db):
    db.load(cards("a"), NOW)
    db.load(cards("x", deck="birds.french_to_dutch"), NOW)
    db.introduce("", 2, NOW)
    assert [c.deck for c in db.due(NOW, scope="birds")] == ["birds.french_to_dutch"]
    assert len(db.due(NOW, limit=1)) == 1


def test_adjust(db):
    db.load(cards("a", "b"), NOW)
    [card, other] = db.introduce("vocabulary", 2, NOW)

    moved = db.adjust(card.id, due_in_days=2, ease=1.5, note="confused with b", reason="very hard", now=NOW)
    assert (moved.due, moved.ease, moved.note) == (NOW + timedelta(days=2), 1.5, "confused with b")
    assert db.changes(target=f"card {card.id}")[0].reason == "very hard"

    assert db.adjust(other.id, suspended=True, now=NOW).suspended
    assert db.due(NOW + timedelta(days=3)) == [db.card(card.id)]
    assert db.stats(now=NOW).suspended == 1

    db.answer(card.id, 4, NOW)
    reset = db.adjust(card.id, reset=True, note="", now=NOW)
    assert (reset.due, reset.reps, reset.interval, reset.note) == (None, 0, 0.0, None)

    with pytest.raises(ValueError):
        db.adjust(card.id, ease=9, now=NOW)
    with pytest.raises(KeyError):
        db.adjust("nope", due_in_days=1)


def test_hardest(db):
    db.load(cards("a", "b", "c"), NOW)
    a, b, c = db.introduce("vocabulary", 3, NOW)
    for rating in (1, 1, 2):
        db.answer(a.id, rating, NOW)
    db.answer(b.id, 1, NOW)
    db.answer(c.id, 4, NOW)
    hardest = db.hardest("vocabulary", NOW)
    assert [(h.card.short_question, h.answers, h.wrong, h.hard) for h in hardest] == [("a", 3, 2, 1), ("b", 1, 1, 0)]


def test_find(db):
    db.load(cards("the tree", "the pen"), NOW)
    assert terms(db.find("TREE")) == ["the tree"]


def test_a_card_without_an_id_gets_the_one_of_the_deck_files(db):
    [card] = cards("a")
    db.load([{k: v for k, v in card.items() if k != "ID"}], NOW)
    assert db.card(card["ID"]) is not None


@pytest.mark.parametrize("card", [{"DECK": "x", "QUESTION": "q"}, {"QUESTION": "q", "ANSWER": "a"}, "nope"])
def test_a_card_must_be_complete(db, card):
    with pytest.raises(ValueError):
        db.load([card], NOW)


def test_media():
    question = '<SOUND="birds/birds-001.mp3/sound.mp3">Which bird is this?'
    assert study.media(question) == [study.Media("sound", "birds/birds-001.mp3/sound.mp3")]
    assert study.plain(question) == "Which bird is this?"


def test_main(tmp_path, capsys):
    save_deck(cards("a", "b"), tmp_path / "raw" / "vocabulary.english_to_french.json")
    db = str(tmp_path / "study.db")
    study.main(["--db", db, "load", str(tmp_path)])
    study.main(["--db", db, "set", "vocabulary", "new_per_day=3", "--reason", "a start"])
    study.main(["--db", db, "summary"])
    study.main(["--db", db, "rules", "vocabulary.english_to_french"])
    out = capsys.readouterr().out
    assert "2 added" in out
    assert "3 new cards a day for vocabulary: vocabulary.english_to_french" in out
    assert "new_per_day = 3" in out


def test_new_cards_at_random(tmp_path):
    db = Study(tmp_path / "study.db", draw=random.Random(7))
    letters = [chr(c) for c in range(ord("a"), ord("a") + 20)]
    db.load(cards(*letters, deck="topography.globe.countries") + cards("x", "y", deck="topography.globe.flags"), NOW)
    db.set_rules("topography.globe.countries", {"new_order": "random"}, "not all the A's first")
    assert db.rules("topography.globe.countries").new_order == "random"
    assert db.rules("topography.globe.flags").new_order == "file"

    first = db.introduce("topography", 6, NOW)
    countries = terms(c for c in first if c.deck.endswith("countries"))
    assert countries != sorted(countries) or countries[0] != "a"  # not the file's order
    # The decks still take turns, and the flags come in their file's order.
    assert [c.deck.rsplit(".", 1)[1] for c in first[:4]] == ["countries", "flags", "countries", "flags"]
    assert terms(c for c in first if c.deck.endswith("flags")) == ["x", "y"]

    rest = db.introduce("topography.globe.countries", 100, NOW)
    assert sorted(countries + terms(rest)) == letters  # every card once


def test_random_cards_still_come_by_version(tmp_path):
    db = Study(tmp_path / "study.db", draw=random.Random(1))
    db.load(cards("new", deck="d.x", version=2) + cards("a", "b", "c", deck="d.x"), NOW)
    db.set_rules("d", {"new_order": "random"})
    assert terms(db.introduce("d", 4, NOW))[-1] == "new"


@pytest.mark.parametrize("value", ["shuffled", 1])
def test_new_order_is_file_or_random(db, value):
    db.load(cards("a"), NOW)
    with pytest.raises(ValueError, match="file, random"):
        db.set_rules("vocabulary", {"new_order": value})
