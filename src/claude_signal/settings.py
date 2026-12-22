"""What the service is told, from the environment.

Under Home Assistant the add-on's run script turns the options into these
variables; anywhere else, set them yourself. The API key is the SDK's own
``ANTHROPIC_API_KEY`` and is not read here.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

DEFAULT_MODEL = "claude-sonnet-5-5"
EFFORTS = ("low", "medium", "high", "xhigh", "max")


@dataclass(frozen=True)
class Settings:
    # Where rssignal is, and the token its /api/send and /api/typing take.
    rssignal_url: str = ""
    rssignal_token: str = ""
    # The bearer token rssignal sends with each message (its ``listen_token``).
    # Empty: no token is asked for.
    token: str = ""
    # Phone numbers whose messages are answered. Nobody else's are, since every
    # answer costs money.
    allowed_senders: frozenset[str] = field(default_factory=frozenset)
    model: str = DEFAULT_MODEL
    effort: str = "low"
    # After this many quiet minutes the next message starts a new conversation:
    # the group's disappearing-message timer, so what Claude remembers is what
    # is still on the screen.
    idle_minutes: float = 20
    # Web search and web fetch. Searches cost extra ($10 per 1000).
    web: bool = True
    data_dir: str = "/data"
    # The group where Claude studies flashcards with you (see flashcards.py),
    # by name; empty for none. Its decks and their pictures and sounds are in
    # flashcards_dir.
    flashcards_group: str = "Flashcards"
    flashcards_dir: str = "/share/flashcards"


def _number(value: str) -> str:
    return re.sub(r"[\s()-]", "", value)


def from_env(env: dict[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env

    def get(name: str, default: str = "") -> str:
        return env.get(f"CLAUDE_SIGNAL_{name}", default).strip()

    effort = get("EFFORT", "low").lower()
    if effort not in EFFORTS:
        raise ValueError(f"CLAUDE_SIGNAL_EFFORT is {effort!r}; one of {', '.join(EFFORTS)}.")
    senders = frozenset(_number(s) for s in re.split(r"[,;\n]+", get("ALLOWED_SENDERS")) if s.strip())
    return Settings(
        rssignal_url=get("RSSIGNAL_URL").rstrip("/"),
        rssignal_token=get("RSSIGNAL_TOKEN"),
        token=get("TOKEN"),
        allowed_senders=senders,
        model=get("MODEL") or DEFAULT_MODEL,
        effort=effort,
        idle_minutes=float(get("IDLE_MINUTES") or 20),
        web=get("WEB", "true").lower() not in ("0", "false", "no", "off"),
        data_dir=get("DATA") or "/data",
        flashcards_group=get("FLASHCARDS_GROUP", "Flashcards"),
        flashcards_dir=get("FLASHCARDS_DIR") or "/share/flashcards",
    )


def allowed(settings: Settings, sender: str) -> bool:
    return _number(sender) in settings.allowed_senders
