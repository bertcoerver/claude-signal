"""What each group has chosen with ``/model`` and ``/effort``, kept in ``groups.json``.

A group that chose nothing uses the add-on's options. A choice is kept until
it is changed again, or set back with ``/model default`` or ``/effort default``;
a restart keeps it. The file also notes the description last given to each
group, so the group's description is set again only when it would change.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import threading

from .settings import EFFORTS, Settings

# What ``/model`` takes besides a full model id.
MODELS = {
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
}

_NAMES = {
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-opus-5-5": "Opus 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
    "claude-fable-5-2": "Fable 5.2",
}


def model_name(model: str) -> str:
    """``claude-sonnet-5-5`` as people say it: ``Sonnet 5.5``."""
    if model in _NAMES:
        return _NAMES[model]
    match = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?", model)
    if match:
        family, major, minor = match.groups()
        return f"{family.title()} {major}" + (f".{minor}" if minor else "")
    return model


def model_id(given: str) -> str:
    given = given.strip().lower()
    return MODELS.get(given, given)


def description(settings: Settings) -> str:
    """What the group's description says: how Claude is set there."""
    web = "web on" if settings.web else "web off"
    return (
        f"Claude {model_name(settings.model)} · effort {settings.effort} · {web}\n"
        "/model and /effort change it; /new, /cost, /help"
    )


class Choices:
    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.Lock()
        self._all: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        if not self.path:
            return {}
        try:
            with open(self.path, encoding="utf-8") as f:
                found = json.load(f)
        except (FileNotFoundError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def _save(self) -> None:
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        new = self.path + ".new"
        with open(new, "w", encoding="utf-8") as f:
            json.dump(self._all, f, ensure_ascii=False, indent=1)
        os.replace(new, self.path)

    def settings(self, key: str, base: Settings) -> Settings:
        """``base`` with what the group chose."""
        with self._lock:
            chosen = self._all.get(key, {})
        changes = {k: chosen[k] for k in ("model", "effort") if chosen.get(k)}
        if changes.get("effort") not in EFFORTS:
            changes.pop("effort", None)
        return dataclasses.replace(base, **changes) if changes else base

    def choose(self, key: str, **values: str | None) -> None:
        """Set ``model`` or ``effort`` for a group; ``None`` goes back to the default."""
        with self._lock:
            chosen = self._all.setdefault(key, {})
            for name, value in values.items():
                if value is None:
                    chosen.pop(name, None)
                else:
                    chosen[name] = value
            self._save()

    def described(self, key: str) -> str:
        with self._lock:
            return self._all.get(key, {}).get("described", "")

    def note_described(self, key: str, text: str) -> None:
        with self._lock:
            self._all.setdefault(key, {})["described"] = text
            self._save()
