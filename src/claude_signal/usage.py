"""What the answers cost: one line per answer in ``usage.jsonl``, for ``/cost``.

The price is worked out when the answer comes, from the tokens in its
``usage`` and the model that gave it (a declined request can be answered by a
fallback model), and kept on the line. That makes it an estimate at list
prices: the Console's billing page is the real number.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

# Dollars per million tokens: input, output, cache read. Writing to the cache
# (5 minutes) costs 1.25 times input. A web search costs a cent besides; reading
# a page costs only the tokens it adds.
PRICES = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
}
# For a model not in the list: the price of the default.
FALLBACK_PRICE = PRICES["claude-sonnet-5-5"]
PER_SEARCH = 0.01


def price(model: str, usage: dict) -> float:
    inp, out, read = PRICES.get(model, FALLBACK_PRICE)
    return (
        usage.get("input_tokens", 0) * inp
        + usage.get("cache_creation_input_tokens", 0) * inp * 1.25
        + usage.get("cache_read_input_tokens", 0) * read
        + usage.get("output_tokens", 0) * out
    ) / 1_000_000 + usage.get("web_searches", 0) * PER_SEARCH


class Ledger:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()

    def record(self, *, model: str, usage: dict, group: str = "", when: float | None = None) -> dict:
        tokens = {
            k: int(usage.get(k) or 0)
            for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        }
        tools = usage.get("server_tool_use") or {}
        tokens["web_searches"] = int(tools.get("web_search_requests") or usage.get("web_searches") or 0)
        line = {"time": time.time() if when is None else when, "group": group, "model": model, **tokens, "cost": round(price(model, tokens), 6)}
        with self._lock:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line) + "\n")
        return line

    def lines(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = f.readlines()
        except FileNotFoundError:
            return []
        out = []
        for row in raw:
            try:
                out.append(json.loads(row))
            except ValueError:
                continue  # a line cut short by a power cut
        return out

    def summary(self, now: float | None = None) -> str:
        """``/cost``'s answer: today and this month, in local time."""
        today = datetime.fromtimestamp(time.time() if now is None else now).astimezone()
        day = month = (0, 0.0, 0, 0, 0)
        for line in self.lines():
            when = datetime.fromtimestamp(line.get("time", 0)).astimezone()
            if (when.year, when.month) != (today.year, today.month):
                continue
            add = (1, line.get("cost", 0.0), _tokens_in(line), line.get("output_tokens", 0), line.get("web_searches", 0))
            month = tuple(a + b for a, b in zip(month, add))
            if when.day == today.day:
                day = tuple(a + b for a, b in zip(day, add))
        return f"Today: {_say(day)}\nThis month: {_say(month)}\n(An estimate at list prices; the Console has the real bill.)"


def _tokens_in(line: dict) -> int:
    return line.get("input_tokens", 0) + line.get("cache_creation_input_tokens", 0) + line.get("cache_read_input_tokens", 0)


def _say(total: tuple) -> str:
    answers, cost, tokens_in, tokens_out, searches = total
    if not answers:
        return "nothing yet"
    noun = "answer" if answers == 1 else "answers"
    said = f"${cost:.2f}, {answers} {noun}, {_k(tokens_in)} tokens in, {_k(tokens_out)} out"
    if searches:
        said += f", {searches} web search" + ("" if searches == 1 else "es")
    return said


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)
