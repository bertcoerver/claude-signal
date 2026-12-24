"""The Flashcards group: Claude as a study partner, with the study database
(:mod:`.study`) as its tools.

Its files are in one folder (``/share/flashcards`` on the Pi)::

    decks/<deck>/raw/<deck name>.json    the cards (see :mod:`.study`)
    content/<path>                       their pictures and sounds, by the path in their tags

The decks are loaded into the study database when the add-on starts and
again whenever a deck file changed, before Claude answers; the cards keep
their progress. The database itself is ``study.db`` in /data.

Before each turn, the day's new cards are brought in (see
:meth:`.study.Study.introduce_new`), and the line in front of the turn says
how many cards are due. Then Claude asks the cards with its tools, records the
answers, and changes the rules when that is what is needed. A card's picture
or sound is sent right after Claude's reply, which holds the question.
"""

from __future__ import annotations

import base64
import json
import logging
import mimetypes
from dataclasses import asdict
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

from .study import RATINGS, Card, Loaded, Rules, Study, deck_files, in_scope, plain

log = logging.getLogger(__name__)

DEFAULT_FOLDER = "/share/flashcards"
# Larger files are not sent: Signal takes up to 100 MB, but a card's
# picture or sound is a fraction of that, and anything bigger is a mistake.
MEDIA_MAX_BYTES = 20 << 20

INSTRUCTIONS = """\
This is their Flashcards group, and you are their study partner. Their \
flashcards are in a study database that you reach through your tools. Cards \
are in decks such as birds.sound_to_french; a scope is all decks (""), a group \
of decks ("birds" holds every deck whose name starts with "birds.") or one deck.

Studying: when they want to study (or just say hello, go or next), take the \
cards that are due (due_cards) and ask them one at a time. Call show_card for \
each card you ask: it gives you the question and the answer, and sends the \
card's picture or sound right after your reply. Write the question in your \
reply, never the answer. When they answer, judge it against the card's answer, \
call record_answer, and ask the next card in the same reply. The ratings:
1 wrong, no answer, or "I don't know"
2 partly right, or right only after a hint or a real struggle
3 right
4 right and easy: they say so, or it plainly cost them nothing
Small spelling mistakes, a missing accent or article don't make a known answer \
wrong; give the exact answer with your verdict. If they rate it themselves \
("easy", "hard", ✅ ⚠️ ❌), go by that. Keep it short: right or wrong, the \
answer, and a word more only when it helps (a mnemonic, how to tell it from a \
look-alike), then the next card. When nothing is due, say so and say when the \
next card is due. The same thing can be in several decks (a bird by its name \
both ways, its photo and its song) and due on the same day: due_cards keeps \
those apart, so ask the cards in its order rather than one right after the \
other.

The rules (how many new cards come in each day, how a card is rescheduled \
after an answer) are a guide, and yours to change with set_rules, \
introduce_cards and adjust_card: when they ask, and on your own when you see a \
reason, such as a deck where most answers are wrong, a card they keep missing, \
or more due cards than they can face. New cards coming in faster than they can \
learn them is discouraging, above all in hard decks (sounds, for one): there, \
bring in few, and let max_learning hold them back while many cards are still \
being learned. Say what you changed in a sentence, and give the reason in the \
call: reasons are kept, and recent_changes shows them in a later conversation. \
Put what is worth remembering about a card in its note (what they confuse it \
with, a mnemonic that worked), and read notes when you ask a card.

The line in front of each of their turns says how many cards are due. Look \
things up with study_overview, hardest_cards or card_history when it helps, \
not every turn.\
"""

_SCOPE = {"type": "string", "description": 'A deck, a group of decks ("birds"), or "" for all decks.'}
_CARD = {"type": "string", "description": "The card's id."}
_REASON = {"type": "string", "description": "Why, in a sentence: kept with the change."}


def _tool(name: str, description: str, properties: dict | None = None, required: tuple[str, ...] = ()) -> dict:
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties or {},
            "required": list(required),
            "additionalProperties": False,
        },
    }


def _rules_help() -> str:
    return "\n".join(f"- {name}: {text}" for name, text in Rules.explain().items())


TOOLS = [
    _tool(
        "due_cards",
        "The cards that are due now, the longest due first (today's new cards included), "
        "with how many are due in all and when the next one gets due.",
        {"scope": _SCOPE, "limit": {"type": "integer", "description": "At most this many (default 10)."}},
    ),
    _tool(
        "show_card",
        "Ask a card: returns its question, answer and note, and sends its picture or sound "
        "right after your reply. Write the question in your reply, not the answer.",
        {"card_id": _CARD},
        ("card_id",),
    ),
    _tool(
        "record_answer",
        "Record their answer to a card with a rating (1 wrong, 2 hard, 3 good, 4 easy) and "
        "reschedule it; returns when it is due again.",
        {
            "card_id": _CARD,
            "rating": {"type": "integer", "enum": [1, 2, 3, 4]},
            "response": {"type": "string", "description": "What they answered."},
        },
        ("card_id", "rating"),
    ),
    _tool(
        "study_overview",
        "How the decks stand (cards, new, being learned, due, held back), how the last days "
        "went (answers per rating, new cards that came in), the days studied in a row, and "
        "how many new cards a day each scope gets.",
        {"scope": _SCOPE, "days": {"type": "integer", "description": "Look back this many days (default 7)."}},
    ),
    _tool(
        "hardest_cards",
        "The cards answered wrong or hard most often lately.",
        {
            "scope": _SCOPE,
            "days": {"type": "integer", "description": "Look back this many days (default 30)."},
            "limit": {"type": "integer", "description": "At most this many (default 10)."},
        },
    ),
    _tool(
        "get_rules",
        "The rules a deck or scope follows, and what each scope sets.",
        {"scope": _SCOPE},
    ),
    _tool(
        "set_rules",
        "Change the rules of a scope; a rule set to null goes back to what the wider scopes "
        "say. A deck follows the most specific scope that sets a rule. The rules:\n" + _rules_help(),
        {
            "scope": _SCOPE,
            "changes": {
                "type": "object",
                "description": 'The rules to change, e.g. {"new_per_day": 2, "max_learning": 5, "new_order": "random"}.',
                "additionalProperties": {"type": ["number", "string", "null"]},
            },
            "reason": _REASON,
        },
        ("scope", "changes", "reason"),
    ),
    _tool(
        "introduce_cards",
        "Bring in new cards now, beside the daily ones: the next new cards of a scope, in "
        "the order of the deck files.",
        {"scope": _SCOPE, "count": {"type": "integer", "minimum": 1, "maximum": 50}, "reason": _REASON},
        ("scope", "count", "reason"),
    ),
    _tool(
        "adjust_card",
        "Change one card: when it is due (in days from now, 0 for now), the interval and ease "
        "its next answer builds on, reset it to new, hold it back (suspended) or let it be "
        'asked again, or replace its note ("" removes it). Give only what changes.',
        {
            "card_id": _CARD,
            "due_in_days": {"type": "number", "minimum": 0},
            "interval_days": {"type": "number", "minimum": 0},
            "ease": {"type": "number"},
            "reset": {"type": "boolean"},
            "suspended": {"type": "boolean"},
            "note": {"type": "string"},
            "reason": _REASON,
        },
        ("card_id", "reason"),
    ),
    _tool(
        "find_cards",
        "Cards whose question or answer holds a text, e.g. to find the card they talk about.",
        {
            "text": {"type": "string"},
            "scope": _SCOPE,
            "limit": {"type": "integer", "description": "At most this many (default 10)."},
        },
        ("text",),
    ),
    _tool(
        "card_history",
        "A card with its last answers and the changes made to it.",
        {"card_id": _CARD},
        ("card_id",),
    ),
    _tool(
        "recent_changes",
        "The last changes to the rules and to cards, with their reasons, the latest first.",
        {"limit": {"type": "integer", "description": "At most this many (default 15)."}},
    ),
]

NAMES = {tool["name"] for tool in TOOLS}


def when(moment: datetime | None, now: datetime, zone: tzinfo | None = None) -> str | None:
    """A moment as Claude reads it best: local time, and how far off.

    >>> now = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
    >>> when(now + timedelta(days=3, hours=1), now, timezone.utc)
    '2026-12-25 09:00 (in 3 days)'
    """
    if moment is None:
        return None
    seconds = (moment - now).total_seconds()
    ahead = abs(seconds)
    if ahead < 90:
        far = "now"
    else:
        if ahead < 90 * 60:
            amount, unit = round(ahead / 60), "minute"
        elif ahead < 36 * 3600:
            amount, unit = round(ahead / 3600), "hour"
        else:
            amount, unit = round(ahead / 86400), "day"
        span = f"{amount} {unit}{'s' if amount != 1 else ''}"
        far = f"in {span}" if seconds > 0 else f"{span} ago"
    return f"{moment.astimezone(zone):%Y-%m-%d %H:%M} ({far})"


def in_a_row(days: list, today) -> int:
    """How many days in a row were studied, up to today (or yesterday, if not yet today)."""
    done = set(days)
    day = today if today in done else today - timedelta(days=1)
    count = 0
    while day in done:
        count += 1
        day -= timedelta(days=1)
    return count


def _about(card) -> set[str]:
    """What a card is about: its answer and its short question, as words to compare."""
    return {s.strip().casefold() for s in (card.answer, plain(card.short_question or "")) if s and s.strip()}


def spread(cards: list, apart: int = 3) -> list:
    """``cards`` in their order, but with cards about the same thing (the same
    answer, or one's answer the other's question) at least ``apart`` places
    apart where that can be done, so one doesn't give the other away.

    >>> from types import SimpleNamespace as C
    >>> cards = [C(id=1, answer="b", short_question="a"), C(id=2, answer="a", short_question="b"),
    ...          C(id=3, answer="c", short_question="d")]
    >>> [c.id for c in spread(cards)]
    [1, 3, 2]
    """
    left, result = list(cards), []
    while left:
        recent = set().union(*(_about(c) for c in result[-(apart - 1):])) if result else set()
        pick = next((c for c in left if not _about(c) & recent), left[0])
        left.remove(pick)
        result.append(pick)
    return result


class Toolbox:
    """The study tools, for one turn: the pictures and sounds of the cards shown
    wait in :attr:`media` until the reply is sent."""

    name = "flashcards"
    tools = TOOLS

    def __init__(self, study: Study, content: Path, zone: tzinfo | None = None, clock=None):
        self.study = study
        self.content = content
        self.zone = zone
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        # (data: URI, what it is) for each picture or sound to send.
        self.media: list[tuple[str, str]] = []

    def instructions(self) -> str:
        return INSTRUCTIONS

    def run(self, name: str, given: dict) -> tuple[str, bool]:
        if name not in NAMES:
            return f"There is no tool {name!r}.", True
        try:
            result = getattr(self, f"_{name}")(**given)
        except TypeError as exc:
            return f"Wrong input: {exc}", True
        except KeyError as exc:
            return f"There is no card {exc.args[0]!r}.", True
        except ValueError as exc:
            return str(exc), True
        return json.dumps(result, ensure_ascii=False), False

    # --- the tools ----------------------------------------------------------

    def _due_cards(self, scope: str = "", limit: int = 10) -> dict:
        now = self.clock()
        due = self.study.due(now, scope)
        return {
            "due": len(due),
            "cards": [self._brief(card) for card in spread(due)[: max(1, limit)]],
            "next_due": when(self.study.next_due(now, scope), now, self.zone),
        }

    def _show_card(self, card_id: str) -> dict:
        card = self._card(card_id)
        result = self._full(card)
        missing = []
        for item in card.media:
            found = self._media(item.path)
            if found:
                self.media.append((found, item.kind))
            else:
                missing.append(item.path)
        if missing:
            result["media_missing"] = (
                f"Not found on the Pi, so not sent: {', '.join(missing)}. Skip the card "
                "(don't record an answer) unless it can be asked without."
            )
        return result

    def _record_answer(self, card_id: str, rating: int, response: str | None = None) -> dict:
        now = self.clock()
        card = self.study.answer(card_id, int(rating), now, response)
        return {
            "rating": RATINGS[int(rating)],
            "next_due": when(card.due, now, self.zone),
            "interval_days": round(card.interval, 2),
            "ease": card.ease,
            "reps": card.reps,
            "still_due": len(self.study.due(now)),
        }

    def _study_overview(self, scope: str = "", days: int = 7) -> dict:
        now = self.clock()
        stats = self.study.stats(scope, now, days)
        decks = [d for d in self.study.decks() if in_scope(d, scope)]
        return {
            "total": {**self._stats(stats, now), "days_studied_in_a_row": in_a_row(
                self.study.reviewed_days(self.zone), now.astimezone(self.zone).date())},
            "decks": [
                {"deck": deck, **{k: v for k, v in self._stats(self.study.stats(deck, now, days), now).items()
                                  if k in ("cards", "new", "learning", "due", "suspended", "answers")}}
                for deck in decks
            ],
            "new_cards_a_day": {
                scope or '"" (all decks)': {"new_per_day": self.study.rules(scope).new_per_day,
                                           "max_learning": self.study.rules(scope).max_learning,
                                           "new_order": {deck: self.study.rules(deck).new_order for deck in d},
                                           "decks": d}
                for scope, d in self.study.plans().items()
            } or "none: no scope sets new_per_day, so no new cards come in by themselves",
        }

    def _hardest_cards(self, scope: str = "", days: int = 30, limit: int = 10) -> list[dict]:
        return [
            {**self._brief(h.card), "answers": h.answers, "wrong": h.wrong, "hard": h.hard, "ease": h.card.ease,
             "answer": h.card.answer, "note": h.card.note}
            for h in self.study.hardest(scope, self.clock(), days, max(1, limit))
        ]

    def _get_rules(self, scope: str = "") -> dict:
        settings = self.study.settings()
        return {
            "follows": asdict(self.study.rules(scope)),
            "set_by": {s or '""': rules for s, rules in settings.items() if in_scope(scope, s) or in_scope(s, scope)},
        }

    def _set_rules(self, scope: str, changes: dict, reason: str) -> dict:
        rules = self.study.set_rules(scope, changes, reason, self.clock())
        return {"now": asdict(rules)}

    def _introduce_cards(self, scope: str, count: int, reason: str) -> dict:
        cards = self.study.introduce(scope, max(0, min(int(count), 50)), self.clock(), reason)
        return {"introduced": [self._brief(card) for card in cards]}

    def _adjust_card(self, card_id: str, reason: str, due_in_days: float | None = None,
                     interval_days: float | None = None, ease: float | None = None, reset: bool = False,
                     suspended: bool | None = None, note: str | None = None) -> dict:
        card = self.study.adjust(
            card_id, due_in_days=due_in_days, interval=interval_days, ease=ease, reset=reset,
            suspended=suspended, note=note, reason=reason, now=self.clock(),
        )
        return self._full(card)

    def _find_cards(self, text: str, scope: str = "", limit: int = 10) -> list[dict]:
        return [{**self._brief(card), "answer": card.answer} for card in self.study.find(text, scope, max(1, limit))]

    def _card_history(self, card_id: str) -> dict:
        card = self._card(card_id)
        now = self.clock()
        return {
            **self._full(card),
            "answers": [
                {"when": when(at, now, self.zone), "rating": RATINGS.get(rating, rating), "response": response}
                for at, rating, response in self.study.answers(card_id)
            ],
            "changes": self._changes(self.study.changes(target=f"card {card_id}"), now),
        }

    def _recent_changes(self, limit: int = 15) -> list[dict]:
        return self._changes(self.study.changes(max(1, limit)), self.clock())

    # --- pieces -------------------------------------------------------------

    def _card(self, card_id: str) -> Card:
        card = self.study.card(card_id)
        if card is None:
            raise KeyError(card_id)
        return card

    @staticmethod
    def _kind(card: Card) -> str:
        kinds = [m.kind for m in card.media]
        return "sound" if "sound" in kinds else "picture" if "image" in kinds else "text"

    def _brief(self, card: Card) -> dict:
        return {
            "id": card.id,
            "deck": card.deck,
            "question": plain(card.short_question or "") or card.text,
            "kind": self._kind(card),
            "new": card.reps == 0 and not self.study.answers(card.id, 1),
        }

    def _full(self, card: Card) -> dict:
        now = self.clock()
        return {
            "id": card.id,
            "deck": card.deck,
            "question": card.text,
            "kind": self._kind(card),
            "answer": card.answer,
            "languages": f"{card.source_language} to {card.target_language}"
            if card.source_language and card.target_language else None,
            "note": card.note,
            "reps": card.reps,
            "ease": card.ease,
            "interval_days": round(card.interval, 2),
            "due": when(card.due, now, self.zone) if card.due else "new: not introduced yet",
            "suspended": card.suspended or None,
        }

    def _stats(self, stats, now: datetime) -> dict:
        return {
            "cards": stats.cards, "new": stats.new, "learning": stats.learning, "due": stats.due,
            "suspended": stats.suspended, f"introduced_in_{stats.days}_days": stats.introduced,
            "answers": stats.answers, "next_due": when(stats.next_due, now, self.zone),
        }

    def _changes(self, changes, now: datetime) -> list[dict]:
        return [
            {"when": when(c.at, now, self.zone), "what": c.target, "change": c.change, "reason": c.reason}
            for c in changes
        ]

    def _media(self, path: str) -> str | None:
        """The file at ``path`` in the content folder, as a data: URI; None if it isn't there."""
        root = self.content.resolve()
        file = (root / path).resolve()
        if not file.is_relative_to(root) or not file.is_file() or file.stat().st_size > MEDIA_MAX_BYTES:
            return None
        kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        data = base64.b64encode(file.read_bytes()).decode("ascii")
        return f"data:{kind};filename={file.name};base64,{data}"


class Flashcards:
    """The Flashcards group's side of the bot: which group it is, its files and its database."""

    def __init__(self, study: Study, folder: str | Path = DEFAULT_FOLDER, group: str = "Flashcards",
                 zone: tzinfo | None = None, clock=None):
        self.study = study
        self.folder = Path(folder)
        self.group = group
        self.zone = zone
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._seen: tuple | None = None

    @property
    def decks(self) -> Path:
        return self.folder / "decks"

    @property
    def content(self) -> Path:
        return self.folder / "content"

    def is_for(self, group: str | None) -> bool:
        return bool(self.group) and (group or "").strip().casefold() == self.group.strip().casefold()

    def refresh(self) -> Loaded | None:
        """Load the deck files if any changed since the last time; what that did, or None."""
        files = deck_files(self.decks) if self.decks.is_dir() else []
        seen = tuple((str(f), f.stat().st_mtime_ns, f.stat().st_size) for f in files)
        if seen == self._seen:
            return None
        loaded = self.study.load_files(self.decks, self.clock()) if files else Loaded()
        self._seen = seen
        log.info("Flashcards: %d deck files in %s: %d cards added, %d updated, %d unchanged.",
                 len(files), self.decks, loaded.added, loaded.updated, loaded.unchanged)
        return loaded

    def prepare(self) -> str:
        """Ready for a turn: the decks loaded, today's new cards in. Returns what
        the line in front of the turn says, e.g. "12 cards due"."""
        try:
            self.refresh()
        except (OSError, ValueError) as exc:
            log.warning("Flashcards: couldn't load the decks: %s", exc)
        now = self.clock()
        new = self.study.introduce_new(now, self.zone)
        if new:
            log.info("Flashcards: %d new cards today.", len(new))
        due = len(self.study.due(now))
        return f"{due} card{'s' if due != 1 else ''} due"

    def toolbox(self) -> Toolbox:
        return Toolbox(self.study, self.content, self.zone, self.clock)
