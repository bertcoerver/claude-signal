"""The request sent to the API, and what is made of the response."""

from __future__ import annotations

import anthropic
import httpx2 as httpx
import pytest
from anthropic.types.beta import BetaMessage

from claude_signal.claude import Claude, ClaudeFailed, answer_from, keepable, reason, request, setup, system_prompt
from claude_signal.settings import Settings


def response(content, stop_reason="end_turn", **extra) -> BetaMessage:
    extra.setdefault("usage", {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3})
    return BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": content, "stop_reason": stop_reason, "stop_sequence": None,
        **extra,
    })


def test_the_request():
    settings = Settings(effort="low", idle_minutes=20, web=False)
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    req = request(settings, msgs)
    assert req["model"] == "claude-sonnet-5-5"
    assert req["output_config"] == {"effort": "low"}
    assert req["cache_control"] == {"type": "ephemeral"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["messages"] is msgs
    assert "thinking" not in req and "temperature" not in req
    assert "tools" not in req and "container" not in req


def test_with_web_the_tools_are_there(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    search, fetch = request(Settings(web=True), [])["tools"]
    assert search["type"] == "web_search_20260318" and search["max_uses"] == 5
    assert search["user_location"] == {"type": "approximate", "timezone": "Europe/Amsterdam"}
    assert fetch["type"] == "web_fetch_20260318" and fetch["max_content_tokens"] == 20000
    assert "search the web" in system_prompt(Settings(web=True))
    assert "no web access" in system_prompt(Settings(web=False))


def test_without_a_named_timezone_search_has_no_location(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    assert "user_location" not in request(Settings(web=True), [])["tools"][0]


def test_the_setup_names_the_model_and_the_tools():
    assert setup(Settings(web=True)) != setup(Settings(web=False))
    assert setup(Settings(model="a")) != setup(Settings(model="b"))


def test_the_system_prompt_is_the_same_every_time():
    """A clock in it would keep the cache from ever being read."""
    assert system_prompt(Settings()) == system_prompt(Settings())
    assert "20 minutes" in system_prompt(Settings(idle_minutes=20))
    assert "7.5 minutes" in system_prompt(Settings(idle_minutes=7.5))


def test_an_answer_keeps_its_whole_content():
    got = answer_from([response([
        {"type": "thinking", "thinking": "", "signature": "abc"},
        {"type": "text", "text": "It is sunny"},
        {"type": "text", "text": " in Utrecht today."},
    ])])
    assert got.text == "It is sunny in Utrecht today."  # blocks split around a citation
    assert got.messages[0]["content"][0] == {"type": "thinking", "thinking": "", "signature": "abc"}
    assert got.usages == [("claude-sonnet-5-5", {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3})]
    assert got.refused is None and not got.fell_back


def test_a_refusal_keeps_nothing():
    got = answer_from([response([], stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber"})])
    assert got.refused == "cyber"
    assert got.messages == []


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
    def __init__(self, *results):
        self.results = list(results)
        self.kwargs = None
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.kwargs = kwargs
        self.calls.append(kwargs)
        result = self.results.pop(0) if len(self.results) > 1 else self.results[0]
        if isinstance(result, Exception):
            raise result
        return result


class FakeClient:
    def __init__(self, *results):
        self.beta = type("Beta", (), {})()
        self.beta.messages = FakeMessages(*results)


def test_ask_sends_the_request():
    client = FakeClient(response([{"type": "text", "text": "Hi"}]))
    got = Claude(Settings(), client=client).ask([{"role": "user", "content": "x"}])
    assert got.text == "Hi"
    assert client.beta.messages.kwargs["fallbacks"] == "default"


SEARCHING = [
    {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "weather"}},
]


def test_a_paused_turn_is_resumed_and_all_of_it_kept():
    paused = response(SEARCHING, stop_reason="pause_turn", container={"id": "cont_1", "expires_at": "2026-12-21T18:00:00Z"},
                      usage={"input_tokens": 50, "output_tokens": 5, "server_tool_use": {"web_search_requests": 1, "web_fetch_requests": 0}})
    final = response([{"type": "text", "text": "Sunny."}])
    client = FakeClient(paused, final)
    asked = [{"role": "user", "content": "weather?"}]
    got = Claude(Settings(), client=client).ask(asked)

    first, second = client.beta.messages.calls
    assert "container" not in first and second["container"] == "cont_1"
    assert second["messages"][:-1] == asked
    assert second["messages"][-1] == {"role": "assistant", "content": SEARCHING}
    assert asked == [{"role": "user", "content": "weather?"}]  # not changed in place
    assert got.text == "Sunny."
    assert got.messages == [{"role": "assistant", "content": SEARCHING},
                            {"role": "assistant", "content": [{"type": "text", "text": "Sunny."}]}]
    assert [u["input_tokens"] for _, u in got.usages] == [50, 10]


def test_a_turn_that_keeps_pausing_gives_up():
    paused = response(SEARCHING, stop_reason="pause_turn")
    client = FakeClient(paused)
    with pytest.raises(ClaudeFailed, match="still searching"):
        Claude(Settings(), client=client).ask([])
    assert len(client.beta.messages.calls) == 6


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


class FakeModels:
    def __init__(self, known):
        self.known = known

    def retrieve(self, model):
        if model not in self.known:
            raise _error(anthropic.NotFoundError, 404, f"model: {model}")
        return object()


def test_a_model_is_checked_with_the_models_api():
    client = FakeClient(response([]))
    client.models = FakeModels({"claude-opus-5-5"})
    claude = Claude(Settings(), client=client)
    assert claude.check_model("claude-opus-5-5") == ""
    assert claude.check_model("claude-nope") == "there's no model called claude-nope"


def test_the_groups_settings_are_used():
    client = FakeClient(response([{"type": "text", "text": "Hi"}]))
    Claude(Settings(), client=client).ask([], Settings(model="claude-opus-5-5", effort="high"))
    assert client.beta.messages.kwargs["model"] == "claude-opus-5-5"
    assert client.beta.messages.kwargs["output_config"] == {"effort": "high"}


# --- a group's own tools ----------------------------------------------------------


class Box:
    name = "box"
    tools = [{"name": "add", "description": "Adds.", "input_schema": {"type": "object", "properties": {}}}]

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def instructions(self):
        return "You can add."

    def run(self, name, given):
        self.calls.append((name, given))
        if self.fail:
            raise RuntimeError("boom")
        return str(sum(given.get("n", []))), False


def call(n, id_="toolu_1"):
    return {"type": "tool_use", "id": id_, "name": "add", "input": {"n": n}}


def test_a_toolbox_is_in_the_request():
    box = Box()
    req = request(Settings(web=True), [], toolbox=box)
    assert [t.get("name") for t in req["tools"]] == ["web_search", "web_fetch", "add"]
    assert "You can add." in req["system"] and "search the web" in req["system"]
    assert "no web access" not in system_prompt(Settings(web=False), box)
    assert request(Settings(web=False), [], toolbox=box)["tools"] == box.tools
    assert setup(Settings(), box) != setup(Settings())


def test_tools_run_until_there_is_an_answer():
    box = Box()
    client = FakeClient(
        response([call([1, 2])], stop_reason="tool_use"),
        response([call([3], "toolu_2")], stop_reason="tool_use"),
        response([{"type": "text", "text": "6 in all."}]),
    )
    asked = [{"role": "user", "content": "add"}]
    got = Claude(Settings(), client=client).ask(asked, toolbox=box)

    assert box.calls == [("add", {"n": [1, 2]}), ("add", {"n": [3]})]
    assert got.text == "6 in all."
    assert [m["role"] for m in got.messages] == ["assistant", "user", "assistant", "user", "assistant"]
    assert got.messages[1]["content"] == [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "3"}]
    third = client.beta.messages.calls[2]["messages"]
    assert third[:1] == asked and third[1:] == got.messages[:4]
    assert len(got.usages) == 3


def test_a_failing_tool_is_an_error_result():
    client = FakeClient(response([call([1])], stop_reason="tool_use"), response([{"type": "text", "text": "Sorry."}]))
    got = Claude(Settings(), client=client).ask([], toolbox=Box(fail=True))
    result = got.messages[1]["content"][0]
    assert result["is_error"] and "boom" in result["content"]


def test_too_many_rounds_still_answer_every_call():
    client = FakeClient(response([call([1])], stop_reason="tool_use"))
    got = Claude(Settings(), client=client).ask([], toolbox=Box())
    assert len(client.beta.messages.calls) == 13  # the first and 12 more rounds
    assert got.stop_reason == "tool_use"
    last = got.messages[-1]
    assert last["role"] == "user" and last["content"][0]["is_error"]
