"""The client for rssignal, against a small stand-in server."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from claude_signal.rssignal import Rssignal, SendFailed


@pytest.fixture
def rssignal():
    got: list[tuple[str, str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        status = 201

        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            got.append((self.path, self.headers.get("Authorization", ""), body))
            data = json.dumps({"ok": True} if self.status < 400 else {"error": "Unknown group."}).encode()
            self.send_response(self.status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/", got, Handler
    server.shutdown()
    server.server_close()


def test_send_and_typing(rssignal):
    url, got, _ = rssignal
    client = Rssignal(url, "tok")
    client.typing("group:AbC=")
    client.send("group:AbC=", "Hello")
    client.typing("group:AbC=", stop=True)
    assert got == [
        ("/api/typing", "Bearer tok", {"to": "group:AbC=", "stop": False}),
        ("/api/send", "Bearer tok", {"to": "group:AbC=", "message": "Hello"}),
        ("/api/typing", "Bearer tok", {"to": "group:AbC=", "stop": True}),
    ]


def test_a_styled_send_says_so(rssignal):
    url, got, _ = rssignal
    Rssignal(url).send("Claude", "**Hi**", styled=True)
    assert got[0][2] == {"to": "Claude", "message": "**Hi**", "text_mode": "styled"}


def test_a_refusal_is_an_error(rssignal):
    url, _, handler = rssignal
    handler.status = 400
    with pytest.raises(SendFailed, match="400.*Unknown group"):
        Rssignal(url).send("Nope", "Hello")


def test_nobody_there_is_an_error():
    with pytest.raises(SendFailed):
        Rssignal("http://127.0.0.1:9").send("x", "y")
