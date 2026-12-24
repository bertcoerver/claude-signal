"""The study database of the Flashcards group: the cards, their progress, every
answer given, and the rules.

One SQLite file holds it all, ``study.db`` in the add-on's /data, so Home
Assistant's backups keep it. The cards come from deck files made elsewhere:
json lists of cards, each a ``deck/raw/<deck name>.json``::

    [{"ID": "…", "DECK": "birds.dutch_to_french", "VERSION": 1,
      "QUESTION": "…", "ANSWER": "…", "SHORT_QUESTION": "…",
      "SOURCE_LANGUAGE": "dutch", "TARGET_LANGUAGE": "french"}, …]

A question may show a picture or play a sound, named by a tag in it with its
path in the content folder: ``<IMAGE="birds/birds-001.jpg/image.jpg">``.

From a shell, for a look at a database or to set rules by hand::

    claude-signal study --db study.db load decks     # the raw/*.json files of every deck
    claude-signal study --db study.db summary
    claude-signal study --db study.db rules birds.sound_to_french
    claude-signal study --db study.db set birds new_per_day=4 --reason "start slowly"

`load` adds the cards it doesn't have yet and updates the content of the ones
it has (matched by ID), keeping their progress. Run it again after a source
added cards to a deck.

Rules
-----

The rules (see `Rules`) say how many new cards come in and how a card is
rescheduled after an answer. They are set per scope: "" (all decks), a group
of decks ("birds", which holds "birds.sound_to_french" and the other birds
decks) or one deck. A deck follows the most specific scope that sets a rule,
and the defaults for what no scope sets. Every change is logged with its
reason, so whoever changes them later (Claude, in the Flashcards group) can
see why they are what they are.

New cards: a card is new until it is introduced, which makes it due. They
come in the order of their deck file, or at random with `new_order` random;
cards added to a deck later (a new version) come after the ones it had. Each day
`introduce_new` brings in up to `new_per_day` new cards for the scope that
sets it, shared by the decks that follow that scope, but not while
`max_learning` or more of their cards are still being learned (introduced and
not yet answered right). Nothing comes in until a scope sets `new_per_day`.

After an answer a card is rescheduled by its rating, by a variant of SM-2,
with the defaults:

    rating  meaning               next interval (days)            ease            reps
    1       wrong, or no answer   retry_minutes (15 minutes)      + wrong_ease    0
    2       hard                  interval * hard_factor (1.2)    + hard_ease     0
    3       good                  interval * ease                                 + 1
    4       easy                  interval * ease * easy_bonus    + easy_ease     + 1

with an interval of at least a day (except after a wrong answer) and at most
`max_interval`, and the ease kept between `min_ease` and `max_ease`.

A single card can be moved, reset, held back (suspended) or given a note
with `adjust`; that is logged too.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Iterable, Iterator

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
    id              TEXT PRIMARY KEY,
    deck            TEXT NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    position        INTEGER NOT NULL,         -- the order of the card in its deck file
    question        TEXT NOT NULL,
    answer          TEXT NOT NULL,
    short_question  TEXT,
    source_language TEXT,
    target_language TEXT,
    ease            REAL NOT NULL DEFAULT 2.5,
    reps            INTEGER NOT NULL DEFAULT 0,
    rating          INTEGER NOT NULL DEFAULT 0,  -- of the last answer
    interval        REAL NOT NULL DEFAULT 0,  -- days
    due             TEXT,                     -- UTC; NULL while the card is new
    introduced      TEXT,                     -- UTC
    suspended       INTEGER NOT NULL DEFAULT 0,
    note            TEXT,                     -- about the card, for whoever asks it
    added           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cards_due ON cards (due);
CREATE INDEX IF NOT EXISTS cards_order ON cards (deck, version, position);

CREATE TABLE IF NOT EXISTS reviews (
    id        INTEGER PRIMARY KEY,
    card_id   TEXT NOT NULL REFERENCES cards (id),
    at        TEXT NOT NULL,                  -- UTC
    rating    INTEGER NOT NULL,
    response  TEXT,                           -- what was answered, if anything
    ease      REAL NOT NULL,                  -- the progress after the answer
    reps      INTEGER NOT NULL,
    interval  REAL NOT NULL,
    due       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_card ON reviews (card_id, at);
CREATE INDEX IF NOT EXISTS reviews_at ON reviews (at);

CREATE TABLE IF NOT EXISTS rules (
    scope     TEXT PRIMARY KEY,               -- "" for all decks, a group of decks, or a deck
    rules     TEXT NOT NULL,                  -- json: the rules this scope sets
    updated   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS changes (
    id        INTEGER PRIMARY KEY,
    at        TEXT NOT NULL,
    target    TEXT NOT NULL,                  -- "rules <scope>" or "card <id>"
    change    TEXT NOT NULL,                  -- json
    reason    TEXT
);
"""

CONTENT = ("deck", "version", "position", "question", "answer", "short_question", "source_language", "target_language")

RATINGS = {1: "wrong", 2: "hard", 3: "good", 4: "easy"}

# A card without an ID gets the one the deck files would give it.
ID_NAMESPACE = uuid.UUID("5d1c8f0e-6b0a-4f3e-9a51-3c2f7b8e4a10")

MEDIA = re.compile(r'<(SOUND|IMAGE)="([^"]+)">')


# Times ----------------------------------------------------------------------

def _iso(moment: datetime) -> str:
    """A moment as stored: UTC, to the second, so that the text sorts in time."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _moment(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text.replace("Z", "+00:00"))


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


def _start_of_day(now: datetime, zone: tzinfo | None) -> datetime:
    local = now.astimezone(zone)
    return datetime.combine(local.date(), time(), local.tzinfo)


# Rules ----------------------------------------------------------------------

def _rule(default, explanation: str, low=None, high=None, choices: tuple[str, ...] = ()):
    return field(default=default, metadata={"explanation": explanation, "low": low, "high": high, "choices": choices})


@dataclass(frozen=True)
class Rules:
    """How new cards come in and how cards are rescheduled. See the module docstring."""

    new_per_day: int = _rule(0, "new cards a day, shared by the decks that follow the scope that sets it", 0, 1000)
    max_learning: int = _rule(
        10, "no new cards while this many of those decks' cards are still being learned (0: no limit)", 0, 10000)
    new_order: str = _rule(
        "file", "which new cards of a deck come first: file (in the order of the deck file) or random",
        choices=("file", "random"))
    retry_minutes: float = _rule(15.0, "a wrong card comes back after this many minutes", 1, 60 * 24 * 30)
    start_ease: float = _rule(2.5, "the ease of a card when it is introduced", 1, 10)
    min_ease: float = _rule(1.3, "the lowest ease", 1, 10)
    max_ease: float = _rule(4.0, "the highest ease", 1, 10)
    wrong_ease: float = _rule(-0.2, "added to the ease after a wrong answer", -5, 5)
    hard_ease: float = _rule(-0.15, "added to the ease after a hard answer", -5, 5)
    easy_ease: float = _rule(0.15, "added to the ease after an easy answer", -5, 5)
    hard_factor: float = _rule(1.2, "the interval is multiplied by this after a hard answer", 0.1, 10)
    easy_bonus: float = _rule(1.3, "and by ease times this after an easy answer", 0.1, 10)
    max_interval: float = _rule(3650.0, "the longest interval, in days", 1, 36500)

    @classmethod
    def explain(cls) -> dict[str, str]:
        """Every rule with its explanation and default."""
        return {f.name: f"{f.metadata['explanation']} (default {f.default})" for f in fields(cls)}

    @classmethod
    def checked(cls, changes: dict) -> dict:
        """`changes` with values of the right type and in range; None (back to the default) stays None."""
        known = {f.name: f for f in fields(cls)}
        result = {}
        for name, value in changes.items():
            if name not in known:
                raise ValueError(f"there is no rule {name!r}; the rules are {', '.join(known)}")
            if value is None:
                result[name] = None
                continue
            spec = known[name]
            choices = spec.metadata["choices"]
            if choices:
                if str(value).strip().lower() not in choices:
                    raise ValueError(f"{name} is one of {', '.join(choices)}, not {value!r}")
                result[name] = str(value).strip().lower()
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise ValueError(f"{name} is a number, not {value!r}") from None
            if spec.type in (int, "int"):
                if number != int(number):
                    raise ValueError(f"{name} is a whole number, not {value!r}")
                number = int(number)
            low, high = spec.metadata["low"], spec.metadata["high"]
            if not low <= number <= high:
                raise ValueError(f"{name} is between {low} and {high}, not {value!r}")
            result[name] = number
        return result


def schedule(ease: float, reps: int, interval: float, rating: int, rules: Rules = Rules()) -> "Progress":
    """The progress of a card after an answer with `rating` (1 to 4).

    >>> schedule(2.5, 0, 0, 3)
    Progress(ease=2.5, reps=1, interval=1.0)
    >>> schedule(2.5, 3, 10, 4)
    Progress(ease=2.65, reps=4, interval=32.5)
    """
    def clamp(value: float) -> float:
        return round(min(max(rules.min_ease, value), rules.max_ease), 6)

    def days(value: float) -> float:
        return float(min(max(1, value), rules.max_interval))

    if rating == 1:
        return Progress(clamp(ease + rules.wrong_ease), 0, rules.retry_minutes / (24 * 60))
    if rating == 2:
        return Progress(clamp(ease + rules.hard_ease), 0, days(interval * rules.hard_factor))
    if rating == 3:
        return Progress(clamp(ease), reps + 1, days(interval * ease))
    if rating == 4:
        return Progress(clamp(ease + rules.easy_ease), reps + 1, days(interval * ease * rules.easy_bonus))
    raise ValueError(f"a rating is 1 (wrong), 2 (hard), 3 (good) or 4 (easy), not {rating!r}")


@dataclass(frozen=True)
class Progress:
    ease: float
    reps: int
    interval: float  # days


def in_scope(deck: str, scope: str) -> bool:
    """Whether `deck` is in `scope`: all decks (""), the deck itself, or a group above it.

    >>> in_scope("birds.sound_to_french", "birds"), in_scope("birdsong.x", "birds")
    (True, False)
    """
    return scope == "" or deck == scope or deck.startswith(scope + ".")


def _merged(settings: dict[str, dict], scope: str) -> Rules:
    values: dict = {}
    for name in _scopes(scope):
        values.update(settings.get(name, {}))
    return Rules(**values)


def _scopes(deck: str) -> list[str]:
    """The scopes a deck follows, the most general first: "", "birds", "birds.sound_to_french"."""
    if not deck:
        return [""]
    parts = deck.split(".")
    return [""] + [".".join(parts[:i]) for i in range(1, len(parts) + 1)]


# Cards ----------------------------------------------------------------------

def deck_files(path: str | Path) -> list[Path]:
    """A deck file, or every raw/*.json file under a folder."""
    path = Path(path)
    return [path] if path.is_file() else sorted(path.glob("**/raw/*.json"))


def _content(card: dict, position: int) -> dict:
    """The columns of a card from the deck files."""
    if not isinstance(card, dict):
        raise ValueError(f"a card is a json object, not {card!r}")
    get = {key.upper(): value for key, value in card.items()}.get
    deck, question, answer = get("DECK"), get("QUESTION"), get("ANSWER")
    if not deck or not question or answer is None:
        raise ValueError(f"a card needs a DECK, a QUESTION and an ANSWER: {card!r}")
    return {
        "id": get("ID") or str(uuid.uuid5(ID_NAMESPACE, f"{deck}\n{question}")),
        "deck": deck, "version": int(get("VERSION") or 1), "position": position,
        "question": question, "answer": str(answer), "short_question": get("SHORT_QUESTION"),
        "source_language": get("SOURCE_LANGUAGE"), "target_language": get("TARGET_LANGUAGE"),
    }


@dataclass(frozen=True)
class Media:
    kind: str  # "image" or "sound"
    path: str  # relative to the content folder


def media(question: str) -> list[Media]:
    """The pictures and sounds a question shows or plays.

    >>> media('<SOUND="birds/birds-001.mp3/sound.mp3">Which bird is this?')
    [Media(kind='sound', path='birds/birds-001.mp3/sound.mp3')]
    """
    return [Media(kind.lower(), path) for kind, path in MEDIA.findall(question)]


def plain(question: str) -> str:
    """A question without its media tags.

    >>> plain('<IMAGE="birds/birds-001.jpg/image.jpg">Which bird is this?')
    'Which bird is this?'
    """
    return MEDIA.sub("", question).strip()


@dataclass(frozen=True)
class Card:
    """A card in the study database, with its progress."""

    id: str
    deck: str
    version: int
    position: int
    question: str
    answer: str
    short_question: str | None
    source_language: str | None
    target_language: str | None
    ease: float
    reps: int
    rating: int
    interval: float
    due: datetime | None
    introduced: datetime | None
    suspended: bool
    note: str | None

    @property
    def media(self) -> list[Media]:
        return media(self.question)

    @property
    def text(self) -> str:
        """The question without its media tags."""
        return plain(self.question)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Card":
        data = {key: row[key] for key in row.keys() if key in cls.__dataclass_fields__}
        return cls(**{
            **data, "due": _moment(row["due"]), "introduced": _moment(row["introduced"]),
            "suspended": bool(row["suspended"]),
        })


@dataclass(frozen=True)
class Stats:
    """The state of the decks in a scope, and how the answers went in the last `days` days."""

    scope: str
    cards: int
    new: int         # not introduced yet
    learning: int    # introduced, not yet answered right (reps 0)
    due: int         # due now
    suspended: int
    days: int
    introduced: int  # in the last `days` days
    answers: dict[str, int]  # per rating, in the last `days` days
    next_due: datetime | None


@dataclass(frozen=True)
class Hard:
    card: Card
    answers: int
    wrong: int
    hard: int


@dataclass(frozen=True)
class Change:
    at: datetime
    target: str
    change: dict
    reason: str | None


@dataclass
class Loaded:
    added: int = 0
    updated: int = 0
    unchanged: int = 0


class Study:
    """The study database in the SQLite file `path`, created when it doesn't exist."""

    def __init__(self, path: str | Path, draw: random.Random | None = None):
        self.path = Path(path)
        # Draws the new cards of a deck whose new_order is random.
        self.draw = draw or random.Random()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(f"{self.path} is of a newer version ({version}) than this code knows")
            db.executescript(SCHEMA)
            db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        """A connection of its own, committed at the end: safe to use from any thread."""
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                yield db

    # Cards in -----------------------------------------------------------------

    def load(self, cards: Iterable[dict], now: datetime | None = None) -> Loaded:
        """Add new cards and update the content of known ones (by ID), keeping their progress.

        A card is a dict as in the deck files (see the module docstring).
        """
        now = _now(now)
        result = Loaded()
        with self._db() as db:
            for position, card in enumerate(cards):
                content = _content(card, position)
                row = db.execute("SELECT * FROM cards WHERE id = ?", (content["id"],)).fetchone()
                if row is None:
                    db.execute(
                        "INSERT INTO cards (id, deck, version, position, question, answer, short_question,"
                        " source_language, target_language, added)"
                        " VALUES (:id, :deck, :version, :position, :question, :answer, :short_question,"
                        " :source_language, :target_language, :added)",
                        {**content, "added": _iso(now)},
                    )
                    result.added += 1
                elif any(row[key] != content[key] for key in CONTENT):
                    db.execute(
                        "UPDATE cards SET " + ", ".join(f"{key} = :{key}" for key in CONTENT) + " WHERE id = :id",
                        content,
                    )
                    result.updated += 1
                else:
                    result.unchanged += 1
        return result

    def load_files(self, path: str | Path, now: datetime | None = None) -> Loaded:
        """Load a deck file, or every raw/*.json file under a folder."""
        total = Loaded()
        for file in deck_files(path):
            data = json.loads(file.read_text(encoding="utf-8"))
            loaded = self.load([data] if isinstance(data, dict) else data, now)
            total.added += loaded.added
            total.updated += loaded.updated
            total.unchanged += loaded.unchanged
        return total

    def decks(self) -> list[str]:
        with self._db() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT deck FROM cards ORDER BY deck")]

    def _check_scope(self, scope: str) -> None:
        if not any(in_scope(deck, scope) for deck in self.decks()):
            raise ValueError(f"there is no deck or group of decks called {scope!r}")

    # Rules --------------------------------------------------------------------

    def _settings(self) -> dict[str, dict]:
        with self._db() as db:
            return {row["scope"]: json.loads(row["rules"]) for row in db.execute("SELECT * FROM rules")}

    def settings(self) -> dict[str, dict]:
        """What every scope sets, by scope ("" for all decks)."""
        return dict(sorted(self._settings().items()))

    def rules(self, scope: str = "") -> Rules:
        """The rules a deck (or a scope) follows: from the most specific scope that sets each."""
        return _merged(self._settings(), scope)

    def set_rules(self, scope: str, changes: dict, reason: str | None = None, now: datetime | None = None) -> Rules:
        """Set rules for `scope`; a rule set to None goes back to what the wider scopes say.

        Raises ValueError for an unknown scope or rule, or a value out of range.
        """
        if scope:
            self._check_scope(scope)
        changes = Rules.checked(changes)
        now = _now(now)
        with self._db() as db:
            row = db.execute("SELECT rules FROM rules WHERE scope = ?", (scope,)).fetchone()
            current = json.loads(row["rules"]) if row else {}
            current.update(changes)
            current = {name: value for name, value in current.items() if value is not None}
            if current:
                db.execute(
                    "INSERT INTO rules (scope, rules, updated) VALUES (?, ?, ?)"
                    " ON CONFLICT (scope) DO UPDATE SET rules = excluded.rules, updated = excluded.updated",
                    (scope, json.dumps(current, sort_keys=True), _iso(now)),
                )
            else:
                db.execute("DELETE FROM rules WHERE scope = ?", (scope,))
            self._log(db, now, f"rules {scope}", changes, reason)
        return self.rules(scope)

    # Studying -----------------------------------------------------------------

    def card(self, card_id: str) -> Card | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return Card.from_row(row) if row else None

    def find(self, text: str, scope: str = "", limit: int = 10) -> list[Card]:
        """Cards whose question or answer contains `text` (ignoring case)."""
        pattern = f"%{text}%"
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM cards WHERE (question LIKE ? OR answer LIKE ? OR short_question LIKE ?)"
                " ORDER BY deck, position",
                (pattern, pattern, pattern),
            ).fetchall()
        return [Card.from_row(row) for row in rows if in_scope(row["deck"], scope)][:limit]

    def due(self, now: datetime | None = None, scope: str = "", limit: int | None = None) -> list[Card]:
        """The cards that are due at `now`, the longest due first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM cards WHERE due IS NOT NULL AND due <= ? AND NOT suspended"
                " ORDER BY due, deck, position",
                (_iso(_now(now)),),
            ).fetchall()
        cards = [Card.from_row(row) for row in rows if in_scope(row["deck"], scope)]
        return cards if limit is None else cards[:limit]

    def next_due(self, now: datetime | None = None, scope: str = "") -> datetime | None:
        """When the first card that isn't due yet gets due."""
        with self._db() as db:
            rows = db.execute(
                "SELECT deck, due FROM cards WHERE due > ? AND NOT suspended ORDER BY due", (_iso(_now(now)),)
            ).fetchall()
        return next((_moment(row["due"]) for row in rows if in_scope(row["deck"], scope)), None)

    def introduce(self, scope: str, count: int, now: datetime | None = None,
                  reason: str | None = None) -> list[Card]:
        """Make the next `count` new cards of `scope` due now, beside the daily new cards.

        New cards come in the order of their version, then of their place in
        the deck file (or at random, see `Rules.new_order`), taking turns
        between the decks of the scope.
        """
        if scope:
            self._check_scope(scope)
        now = _now(now)
        decks, settings = [d for d in self.decks() if in_scope(d, scope)], self._settings()
        with self._db() as db:
            cards = self._introduce(db, decks, count, now, settings)
            if cards:
                self._log(db, now, f"introduce {scope}", {"cards": len(cards)}, reason)
        return cards

    def _introduce(self, db: sqlite3.Connection, decks: list[str], count: int, now: datetime,
                   settings: dict[str, dict]) -> list[Card]:
        """The next `count` new cards of `decks`, made due: by version, then
        taking turns between the decks, each deck's cards in its `new_order`."""
        if count <= 0 or not decks:
            return []
        marks = ", ".join("?" * len(decks))
        rows = db.execute(
            f"SELECT id, deck, version, position FROM cards WHERE due IS NULL AND NOT suspended"
            f" AND deck IN ({marks})",
            decks,
        ).fetchall()
        rules = {deck: _merged(settings, deck) for deck in decks}
        turn: dict[str, int] = {}  # each card's place among the new cards of its deck
        for deck in decks:
            mine = [r for r in rows if r["deck"] == deck]
            if rules[deck].new_order == "random":
                mine.sort(key=lambda r: (r["version"], self.draw.random()))
            else:
                mine.sort(key=lambda r: (r["version"], r["position"]))
            turn.update((r["id"], place) for place, r in enumerate(mine))
        rows.sort(key=lambda r: (r["version"], turn[r["id"]], r["deck"]))
        ids = [r["id"] for r in rows[:count]]
        for row in rows[:count]:
            db.execute(
                "UPDATE cards SET due = ?, introduced = ?, ease = ? WHERE id = ?",
                (_iso(now), _iso(now), rules[row["deck"]].start_ease, row["id"]),
            )
        return [Card.from_row(db.execute("SELECT * FROM cards WHERE id = ?", (i,)).fetchone()) for i in ids]

    def plans(self) -> dict[str, list[str]]:
        """The decks that share the daily new cards of each scope that sets `new_per_day`."""
        scopes = [scope for scope, rules in self._settings().items() if "new_per_day" in rules]
        plans: dict[str, list[str]] = {}
        for deck in self.decks():
            matching = [scope for scope in scopes if in_scope(deck, scope)]
            if matching:
                plans.setdefault(max(matching, key=len), []).append(deck)
        return plans

    def introduce_new(self, now: datetime | None = None, zone: tzinfo | None = None) -> list[Card]:
        """Bring in today's new cards (see the module docstring); call it as often as you like.

        `zone` decides when a day starts (the local time zone by default).
        """
        now = _now(now)
        today = _iso(_start_of_day(now, zone))
        introduced = []
        plans, settings = self.plans(), self._settings()
        with self._db() as db:
            for scope, decks in plans.items():
                rules = _merged(settings, scope)
                marks = ", ".join("?" * len(decks))
                counts = db.execute(
                    f"SELECT SUM(introduced >= ?) AS today,"
                    f" SUM(due IS NOT NULL AND reps = 0 AND NOT suspended) AS learning"
                    f" FROM cards WHERE deck IN ({marks})",
                    (today, *decks),
                ).fetchone()
                room = rules.new_per_day - (counts["today"] or 0)
                if rules.max_learning:
                    room = min(room, rules.max_learning - (counts["learning"] or 0))
                introduced += self._introduce(db, decks, room, now, settings)
        return introduced

    def answer(self, card_id: str, rating: int, now: datetime | None = None, response: str | None = None) -> Card:
        """Record an answer to a card and reschedule it (see `schedule`)."""
        now = _now(now)
        settings = self._settings()
        with self._db() as db:
            row = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            if row is None:
                raise KeyError(card_id)
            progress = schedule(row["ease"], row["reps"], row["interval"], rating, _merged(settings, row["deck"]))
            due = _iso(now + timedelta(days=progress.interval))
            db.execute(
                "UPDATE cards SET ease = ?, reps = ?, rating = ?, interval = ?, due = ?,"
                " introduced = COALESCE(introduced, ?) WHERE id = ?",
                (progress.ease, progress.reps, rating, progress.interval, due, _iso(now), card_id),
            )
            db.execute(
                "INSERT INTO reviews (card_id, at, rating, response, ease, reps, interval, due)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (card_id, _iso(now), rating, response, progress.ease, progress.reps, progress.interval, due),
            )
        return self.card(card_id)

    def adjust(
        self, card_id: str, *, due_in_days: float | None = None, interval: float | None = None,
        ease: float | None = None, reset: bool = False, suspended: bool | None = None,
        note: str | None = None, reason: str | None = None, now: datetime | None = None,
    ) -> Card:
        """Change one card by hand.

        `due_in_days` moves its due moment (0: now); `interval` and `ease`
        set what its next answer builds on; `reset` makes it new again;
        `suspended` holds it back from being asked (or lets it be asked
        again); `note` replaces its note ("" removes it).
        """
        now = _now(now)
        card = self.card(card_id)
        if card is None:
            raise KeyError(card_id)
        rules = self.rules(card.deck)
        updates: dict = {}
        if reset:
            updates.update(ease=rules.start_ease, reps=0, rating=0, interval=0.0, due=None, introduced=None)
        if due_in_days is not None:
            if not 0 <= due_in_days <= rules.max_interval:
                raise ValueError(f"due_in_days is between 0 and {rules.max_interval}")
            updates["due"] = _iso(now + timedelta(days=due_in_days))
            if card.introduced is None:
                updates["introduced"] = _iso(now)
        if interval is not None:
            if not 0 <= interval <= rules.max_interval:
                raise ValueError(f"interval is between 0 and {rules.max_interval}")
            updates["interval"] = float(interval)
        if ease is not None:
            if not rules.min_ease <= ease <= rules.max_ease:
                raise ValueError(f"ease is between {rules.min_ease} and {rules.max_ease}")
            updates["ease"] = float(ease)
        if suspended is not None:
            updates["suspended"] = int(suspended)
        if note is not None:
            updates["note"] = note or None
        if not updates:
            return card
        with self._db() as db:
            db.execute(
                "UPDATE cards SET " + ", ".join(f"{key} = :{key}" for key in updates) + " WHERE id = :id",
                {**updates, "id": card_id},
            )
            self._log(db, now, f"card {card_id}", updates, reason)
        return self.card(card_id)

    # Looking back ---------------------------------------------------------------

    def stats(self, scope: str = "", now: datetime | None = None, days: int = 7) -> Stats:
        """How the decks of `scope` stand, and how the last `days` days went."""
        now = _now(now)
        since = _iso(now - timedelta(days=days))
        with self._db() as db:
            cards = [row for row in db.execute("SELECT * FROM cards") if in_scope(row["deck"], scope)]
            reviews = [
                row for row in db.execute(
                    "SELECT reviews.rating, cards.deck FROM reviews JOIN cards ON cards.id = reviews.card_id"
                    " WHERE reviews.at >= ?", (since,))
                if in_scope(row["deck"], scope)
            ]
        active = [c for c in cards if not c["suspended"]]
        future = sorted(c["due"] for c in active if c["due"] and c["due"] > _iso(now))
        return Stats(
            scope=scope,
            cards=len(cards),
            new=sum(c["due"] is None for c in active),
            learning=sum(c["due"] is not None and c["reps"] == 0 for c in active),
            due=sum(c["due"] is not None and c["due"] <= _iso(now) for c in active),
            suspended=len(cards) - len(active),
            days=days,
            introduced=sum(c["introduced"] is not None and c["introduced"] >= since for c in cards),
            answers={name: sum(r["rating"] == rating for r in reviews) for rating, name in RATINGS.items()},
            next_due=_moment(future[0]) if future else None,
        )

    def hardest(self, scope: str = "", now: datetime | None = None, days: int = 30, limit: int = 10) -> list[Hard]:
        """The cards answered wrong or hard most often in the last `days` days."""
        since = _iso(_now(now) - timedelta(days=days))
        with self._db() as db:
            rows = db.execute(
                "SELECT cards.*, COUNT(*) AS answers, SUM(reviews.rating = 1) AS wrong,"
                " SUM(reviews.rating = 2) AS hard"
                " FROM reviews JOIN cards ON cards.id = reviews.card_id WHERE reviews.at >= ?"
                " GROUP BY cards.id HAVING wrong + hard > 0"
                " ORDER BY wrong + hard DESC, CAST(wrong + hard AS REAL) / COUNT(*) DESC, cards.ease",
                (since,),
            ).fetchall()
        hard = [Hard(Card.from_row(r), r["answers"], r["wrong"], r["hard"]) for r in rows if in_scope(r["deck"], scope)]
        return hard[:limit]

    def answers(self, card_id: str, limit: int = 20) -> list[tuple[datetime, int, str | None]]:
        """The last answers to a card: (when, rating, response), the latest first."""
        with self._db() as db:
            rows = db.execute(
                "SELECT at, rating, response FROM reviews WHERE card_id = ? ORDER BY at DESC, id DESC LIMIT ?",
                (card_id, limit),
            ).fetchall()
        return [(_moment(r["at"]), r["rating"], r["response"]) for r in rows]

    def changes(self, limit: int = 20, target: str | None = None) -> list[Change]:
        """The last changes to the rules and to cards, the latest first."""
        query, params = "SELECT * FROM changes", []
        if target:
            query += " WHERE target = ?"
            params.append(target)
        query += " ORDER BY id DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, (*params, limit)).fetchall()
        return [Change(_moment(r["at"]), r["target"], json.loads(r["change"]), r["reason"]) for r in rows]

    def reviewed_days(self, zone: tzinfo | None = None) -> list[date]:
        """The days (in `zone`, local by default) on which a card was answered, oldest first."""
        with self._db() as db:
            moments = [_moment(row[0]) for row in db.execute("SELECT at FROM reviews")]
        return sorted({moment.astimezone(zone).date() for moment in moments})

    @staticmethod
    def _log(db: sqlite3.Connection, now: datetime, target: str, change: dict, reason: str | None) -> None:
        db.execute(
            "INSERT INTO changes (at, target, change, reason) VALUES (?, ?, ?, ?)",
            (_iso(now), target, json.dumps(change, sort_keys=True, ensure_ascii=False), reason),
        )


# Command line -------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="claude-signal study", description="Look at or change a study database.")
    parser.add_argument("--db", required=True, help="the SQLite file (created when it doesn't exist)")
    commands = parser.add_subparsers(dest="command", required=True)
    load = commands.add_parser("load", help="load deck files (raw/*.json), keeping the progress")
    load.add_argument("paths", nargs="+", help="deck files, or folders to search for raw/*.json")
    commands.add_parser("summary", help="cards, new, learning and due cards per deck")
    rules = commands.add_parser("rules", help="the rules a deck or scope follows")
    rules.add_argument("scope", nargs="?", default="")
    set_ = commands.add_parser("set", help="set rules for a scope: name=value (name= goes back to the default)")
    set_.add_argument("scope", help='a deck, a group of decks, or "" for all decks')
    set_.add_argument("rules", nargs="+")
    set_.add_argument("--reason")
    args = parser.parse_args(argv)

    study = Study(args.db)
    if args.command == "load":
        for path in args.paths:
            loaded = study.load_files(path)
            print(f"{path}: {loaded.added} added, {loaded.updated} updated, {loaded.unchanged} unchanged")
    elif args.command == "summary":
        rows = [study.stats(deck) for deck in study.decks()]
        width = max((len(r.scope) for r in rows), default=4)
        print(f"{'deck':<{width}}  {'cards':>5}  {'new':>5}  {'learn':>5}  {'due':>5}")
        for r in rows:
            print(f"{r.scope:<{width}}  {r.cards:>5}  {r.new:>5}  {r.learning:>5}  {r.due:>5}")
        for scope, decks in study.plans().items():
            print(f"{study.rules(scope).new_per_day} new cards a day for {scope or 'all decks'}: {', '.join(decks)}")
    elif args.command == "rules":
        current = asdict(study.rules(args.scope))
        for name, explanation in Rules.explain().items():
            print(f"{name:>14} = {current[name]:<8} {explanation}")
    else:
        changes = {}
        for item in args.rules:
            name, _, value = item.partition("=")
            changes[name] = value or None
        study.set_rules(args.scope, changes, args.reason)
        print(study.settings())


if __name__ == "__main__":
    main()
