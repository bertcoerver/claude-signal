"""``claude-signal serve``: the HTTP side, and the program's entry point.

``POST /message``
    What rssignal posts for each message in a group it listens to::

        {"text": "...", "from": "+31600000000", "from_name": "...",
         "to": "group:AbC…=", "group": "Claude", "timestamp": 1733222000000,
         "attachments": [{"content_type": "image/jpeg", "data": "<base64>", ...}]}

    ``attachments`` only when there are any; then ``text`` may be empty.

    With a ``token`` set, only with that as a bearer token. Answered with 202
    as soon as the message is queued: rssignal must not wait for Claude. A
    sender not in ``allowed_senders`` gets 403 and no answer, and is named in
    the log so they can be added.
``GET /``
    ``{"ok": true, ...}``, for a quick check that it runs.
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from .bot import Bot
from .choices import Choices
from .claude import Claude, setup
from .conversations import Conversations
from .flashcards import Flashcards
from .rssignal import Rssignal
from .settings import Settings, allowed, from_env
from .study import Study
from .study import main as study_main
from .usage import Ledger

log = logging.getLogger("claude_signal")

DEFAULT_PORT = 8098
# A message with photos in it: rssignal scales them down, but a few of them
# at up to 10 MB each, in base64, must still fit.
MAX_BODY = 64 << 20


class Handler(BaseHTTPRequestHandler):
    bot: Bot
    settings: Settings
    server_version = f"claude-signal/{__version__}"

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - the stdlib's name
        log.debug("%s %s", self.address_string(), format % args)

    def _json(self, status: HTTPStatus, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/") in ("", "/health"):
            self._json(HTTPStatus.OK, {"ok": True, "version": __version__, "model": self.settings.model})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.rstrip("/") != "/message":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        token = self.settings.token
        if token:
            given = self.headers.get("Authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
                log.warning("Refused a message from %s: wrong or missing token.", self.address_string())
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Wrong or missing token."})
                return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length > MAX_BODY or length < 0:
            log.warning("Refused a message of %s bytes: more than %s.", length, MAX_BODY)
            self.close_connection = True
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Too large."})
            return
        try:
            message = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(message, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": f"Not a message: {exc}"})
            return
        text, sender, to = (str(message.get(k) or "").strip() for k in ("text", "from", "to"))
        if not (text or message.get("attachments")) or not to:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "A message needs 'to', and 'text' or 'attachments'."})
            return
        if not allowed(self.settings, sender):
            log.warning("Ignored a message from %s: not in allowed_senders.", sender or "(nobody)")
            self._json(HTTPStatus.FORBIDDEN, {"error": "Sender not allowed."})
            return
        self.bot.receive({**message, "text": text, "to": to})
        self._json(HTTPStatus.ACCEPTED, {"queued": True})


def make_server(bot: Bot, settings: Settings, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"bot": bot, "settings": settings})
    server_class = type("Server", (ThreadingHTTPServer,), {"daemon_threads": True})
    return server_class((host, port), handler)


def flashcards(settings: Settings) -> Flashcards | None:
    """The Flashcards group's side, with its decks loaded; None if there is no such group."""
    if not settings.flashcards_group:
        return None
    found = Flashcards(Study(os.path.join(settings.data_dir, "study.db")), settings.flashcards_dir,
                       settings.flashcards_group)
    if not found.decks.is_dir():
        log.warning("Flashcards: no decks in %s yet; put them there (see the documentation).", found.decks)
    try:
        found.refresh()
    except (OSError, ValueError) as exc:
        log.warning("Flashcards: couldn't load the decks: %s", exc)
    return found


def build(settings: Settings, claude=None, rssignal=None) -> Bot:
    return Bot(
        claude=claude or Claude(settings),
        rssignal=rssignal or Rssignal(settings.rssignal_url, settings.rssignal_token),
        conversations=Conversations(os.path.join(settings.data_dir, "conversations.json"), settings.idle_minutes, setup(settings)),
        ledger=Ledger(os.path.join(settings.data_dir, "usage.jsonl")),
        settings=settings,
        choices=Choices(os.path.join(settings.data_dir, "groups.json")),
        flashcards=flashcards(settings),
    )


def main(argv: list[str] | None = None) -> int:
    given = list(sys.argv[1:] if argv is None else argv)
    if given[:1] == ["study"]:  # its own arguments, all of them
        study_main(given[1:])
        return 0
    parser = argparse.ArgumentParser(prog="claude-signal", description="Talk with Claude in a Signal group, through rssignal.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="Answer the messages rssignal posts.")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--log-level", default=os.environ.get("CLAUDE_SIGNAL_LOG_LEVEL", "info"))
    sub.add_parser("study", help="Look at or change a study database (claude-signal study --help).", add_help=False)
    args = parser.parse_args(given)

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.log_level.lower() != "debug":
        # The SDK's HTTP client logs every request at info.
        for name in ("httpx", "httpx2"):
            logging.getLogger(name).setLevel(logging.WARNING)
    settings = from_env()
    if not settings.rssignal_url:
        parser.error("CLAUDE_SIGNAL_RSSIGNAL_URL is not set: where is rssignal?")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        parser.error("ANTHROPIC_API_KEY is not set.")
    if not settings.allowed_senders:
        log.warning("allowed_senders is empty: no message will be answered.")
    if not settings.token:
        log.warning("No token set: anything on the network may post messages here.")

    server = make_server(build(settings), settings, args.host, args.port)
    log.info("claude-signal %s on %s:%s, %s at effort %s, web %s, new conversation after %g idle minutes",
             __version__, args.host, args.port, settings.model, settings.effort, "on" if settings.web else "off", settings.idle_minutes)
    if settings.flashcards_group:
        log.info("Studying flashcards in the group %r, from %s.", settings.flashcards_group, settings.flashcards_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
