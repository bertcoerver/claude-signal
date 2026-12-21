"""An answer cut into messages Signal takes whole.

rssignal shortens a message body to 2000 bytes (UTF-8), so a longer answer is
sent as several messages, each cut where a reader would pause: between
paragraphs if one is near enough, else between lines, sentences or words.
"""

from __future__ import annotations

MAX_BYTES = 2000

# Tried in this order. A cut is taken only if it keeps at least a third of what
# would fit, so a paragraph break near the start doesn't leave a tiny message.
_BREAKS = ("\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " ")


def pieces(text: str, limit: int = MAX_BYTES) -> list[str]:
    text = text.strip()
    out: list[str] = []
    while len(text.encode()) > limit:
        cut = _cut(text, limit)
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    if text:
        out.append(text)
    return out


def _cut(text: str, limit: int) -> int:
    """Where to end the first piece: an index into ``text``."""
    # The longest start that fits, not splitting a character.
    head = text.encode()[:limit].decode("utf-8", "ignore")
    for brk in _BREAKS:
        at = head.rfind(brk)
        if at >= len(head) // 3:
            return at + len(brk)
    return len(head)
