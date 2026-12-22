"""Talking back through rssignal: ``/api/send``, ``/api/typing`` and ``/api/group``."""

from __future__ import annotations

import json
import logging
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

TIMEOUT = 60


class SendFailed(Exception):
    pass


class Rssignal:
    def __init__(self, url: str, token: str = ""):
        self.url = url.rstrip("/")
        self.token = token

    def _post(self, path: str, body: dict, timeout: float = TIMEOUT) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = Request(self.url + path, data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urlopen(req, timeout=timeout) as answer:
                return json.loads(answer.read() or b"{}")
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise SendFailed(f"{path}: {exc.code} {detail}") from exc
        except (URLError, OSError, ValueError) as exc:
            raise SendFailed(f"{path}: {exc}") from exc

    def send(self, to: str, message: str, styled: bool = False, attachments: list[str] | None = None) -> None:
        """``styled``: rssignal turns **bold** and the like into Signal's text
        styles. ``attachments``: files as ``data:`` URIs (or base64)."""
        body: dict = {"to": to, "message": message}
        if styled:
            body["text_mode"] = "styled"
        if attachments:
            body["attachments"] = attachments
        self._post("/api/send", body, timeout=TIMEOUT * 2 if attachments else TIMEOUT)

    def describe(self, to: str, description: str) -> None:
        """Set the group's description (rssignal 0.14.2 or later)."""
        self._post("/api/group", {"to": to, "description": description})

    def typing(self, to: str, stop: bool = False) -> None:
        self._post("/api/typing", {"to": to, "stop": stop}, timeout=15)
