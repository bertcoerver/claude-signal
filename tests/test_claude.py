"""The request sent to the API, and what is made of the response."""

from __future__ import annotations

import anthropic
import httpx2 as httpx
import pytest
from anthropic.types.beta import BetaMessage

from claude_signal.claude import Claude, ClaudeFailed, answer_from, keepable, reason, request, system_prompt
from claude_signal.settings import Settings


def response(content, stop_reason="end_turn", **extra) -> BetaMessage:
    return BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3},
        **extra,
    })


def test_the_request():
    settings = Settings(effort="low", idle_minutes=20)
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    req = request(settings, msgs)
    assert req["model"] == "claude-sonnet-5-5"
    assert req["output_config"] == {"effort": "low"}
    assert req["cache_control"] == {"type": "ephemeral"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["messages"] is msgs
    assert "thinking" not in req and "temperature" not in req


def test_the_system_prompt_is_the_same_every_time():
    """A clock in it would keep the cache from ever being read."""
    assert system_prompt(Settings()) == system_prompt(Settings())
    assert "20 minutes" in system_prompt(Settings(idle_minutes=20))
    assert "7.5 minutes" in system_prompt(Settings(idle_minutes=7.5))


def test_an_answer_keeps_its_whole_content():
    got = answer_from(response([
        {"type": "thinking", "thinking": "", "signature": "abc"},
        {"type": "text", "text": "Hello. "},
        {"type": "text", "text": "Again."},
    ]))
    assert got.text == "Hello.\n\nAgain."
    assert got.content[0] == {"type": "thinking", "thinking": "", "signature": "abc"}
    assert got.usage["cache_read_input_tokens"] == 3
    assert got.refused is None and not got.fell_back


def test_a_refusal_keeps_nothing():
    got = answer_from(response([], stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"}))
    assert got.refused == "cyber"
    assert got.content == []


def test_a_fallback_part_way_drops_the_declined_thinking():
    content = [
        {"type": "thinking", "thinking": "", "signature": "a"},
        {"type": "text", "text": "Partly"},
        {"type": "fallback", "from": {"model": "x"}, "to": {"model": "y"}},
        {"type": "thinking", "thinking": "", "signature": "b"},
        {"type": "text", "text": "rest"},
    ]
    assert [b.get("signature") or b.get("text") or b["type"] for b in keepable(content)] == ["Partly", "fallback", "b", "rest"]


class FakeMessages:
    def __init__(self, result):
        self.result = result
        self.kwargs = None

    def create(self, **kwargs):
        self.kwargs = kwargs
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class FakeClient:
    def __init__(self, result):
        self.beta = type("Beta", (), {})()
        self.beta.messages = FakeMessages(result)


def test_ask_sends_the_request():
    client = FakeClient(response([{"type": "text", "text": "Hi"}]))
    got = Claude(Settings(), client=client).ask([{"role": "user", "content": "x"}])
    assert got.text == "Hi"
    assert client.beta.messages.kwargs["fallbacks"] == "default"


def _error(cls, status, message="nope"):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    body = {"type": "error", "error": {"type": "x", "message": message}}
    return cls(message, response=httpx.Response(status, request=req, json=body), body=body)


@pytest.mark.parametrize(
    ("exc", "said"),
    [
        (_error(anthropic.RateLimitError, 429), "rate limit, try again in a minute"),
        (_error(anthropic.AuthenticationError, 401), "the API key was refused"),
        (_error(anthropic.InternalServerError, 529), "the API is overloaded or down, try again shortly"),
        (_error(anthropic.BadRequestError, 400, "Your credit balance is too low"), "the account is out of credit"),
        (_error(anthropic.BadRequestError, 400, "messages: bad"), "error 400: messages: bad"),
    ],
)
def test_errors_become_a_short_reason(exc, said):
    assert reason(exc) == said
    with pytest.raises(ClaudeFailed, match=said.split(",")[0]):
        Claude(Settings(), client=FakeClient(exc)).ask([])


def test_a_spend_limit_is_not_a_rate_limit():
    cls = getattr(anthropic, "EnforcedSpendLimitReachedError", None)
    if cls is None:
        pytest.skip("this SDK has no such error")
    assert reason(_error(cls, 429)) == "the spend limit is reached (see the Console)"


def test_no_connection():
    exc = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    assert reason(exc) == "couldn't reach the API"
