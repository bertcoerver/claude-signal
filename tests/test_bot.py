from __future__ import annotations

import pytest

from claude_signal.bot import Bot, command, heading
from claude_signal.claude import ClaudeFailed
from claude_signal.conversations import Conversations
from claude_signal.usage import Ledger

from .fakes import FakeClaude, FakeRssignal, answer

GROUP = "group:AbC="
NOON = 1_766_318_400.0  # some fixed moment


class Clock:
    def __init__(self, now: float = NOON):
        self.now = now

    def __call__(self) -> float:
        return self.now


def message(text: str, to: str = GROUP) -> dict:
    return {"text": text, "from": "+31600000001", "from_name": "Sam", "to": to, "group": "Claude"}


@pytest.fixture
def parts(tmp_path):
    claude, rssignal, clock = FakeClaude(), FakeRssignal(), Clock()
    bot = Bot(
        claude=claude,
        rssignal=rssignal,
        conversations=Conversations(str(tmp_path / "conversations.json"), idle_minutes=20),
        ledger=Ledger(str(tmp_path / "usage.jsonl")),
        clock=clock,
        typing_every=0.01,
    )
    return bot, claude, rssignal, clock


def written(messages: list[dict]) -> list[str]:
    """What was written in the last user turn, without the time-and-name lines."""
    return [b["text"] for b in messages[-1]["content"] if b["type"] == "text" and not b["text"].startswith("[")]


def test_a_message_is_answered_in_its_group(parts):
    bot, claude, rssignal, _ = parts
    bot.handle(GROUP, [message("Hi there")])
    assert rssignal.sent == [(GROUP, "Hello!")]
    (asked,) = claude.asked
    assert asked[-1]["role"] == "user"
    assert written(asked) == ["Hi there"]


def test_the_turn_starts_with_the_time_and_name(parts):
    bot, claude, _, clock = parts
    bot.handle(GROUP, [message("Hi")])
    first, rest = claude.asked[0][-1]["content"]
    assert first == {"type": "text", "text": heading(clock.now, "Sam")}
    assert first["text"].endswith(" · Sam]")
    assert rest == {"type": "text", "text": "Hi"}


def test_typing_shows_while_claude_thinks_and_stops_after(parts):
    bot, _, rssignal, _ = parts
    bot.handle(GROUP, [message("Hi")])
    assert rssignal.typing_calls[0] == (GROUP, False)
    assert rssignal.typing_calls[-1] == (GROUP, True)


def test_the_answer_is_kept_whole_for_the_next_turn(parts):
    bot, claude, _, clock = parts
    bot.handle(GROUP, [message("First")])
    clock.now += 60
    bot.handle(GROUP, [message("Second")])
    second = claude.asked[1]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    assert second[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig"}


@pytest.mark.parametrize(("minutes", "kept"), [(19, True), (21, False)])
def test_a_quiet_group_starts_over(parts, minutes, kept):
    bot, claude, _, clock = parts
    bot.handle(GROUP, [message("First")])
    clock.now += minutes * 60
    bot.handle(GROUP, [message("Second")])
    assert len(claude.asked[1]) == (3 if kept else 1)


def test_groups_have_conversations_of_their_own(parts):
    bot, claude, _, _ = parts
    bot.handle(GROUP, [message("In one")])
    bot.handle("group:Other=", [message("In another", to="group:Other=")])
    assert len(claude.asked[1]) == 1


def test_messages_written_while_claude_answers_become_one_turn(parts):
    bot, claude, rssignal, _ = parts
    claude.hold = __import__("threading").Event()
    bot.receive(message("One"))
    assert claude.started.wait(5)
    bot.receive(message("Two"))
    bot.receive(message("Three"))
    claude.hold.set()
    assert bot.wait(5)
    assert len(claude.asked) == 2
    assert written(claude.asked[1]) == ["Two", "Three"]
    assert rssignal.texts() == ["Hello!", "Hello!"]


def test_new_forgets_the_conversation(parts):
    bot, claude, rssignal, _ = parts
    bot.handle(GROUP, [message("First")])
    bot.handle(GROUP, [message("/new")])
    assert rssignal.texts()[-1] == "New conversation."
    bot.handle(GROUP, [message("Second")])
    assert len(claude.asked) == 2
    assert len(claude.asked[1]) == 1


def test_new_with_text_starts_with_it(parts):
    bot, claude, rssignal, _ = parts
    bot.handle(GROUP, [message("First")])
    bot.handle(GROUP, [message("/NEW what is 2+2?")])
    assert len(claude.asked[1]) == 1
    assert written(claude.asked[1]) == ["what is 2+2?"]
    assert "New conversation." not in rssignal.texts()


def test_what_came_before_new_in_one_batch_is_answered_first(parts):
    bot, claude, _, _ = parts
    bot.handle(GROUP, [message("Old question"), message("/new"), message("New question")])
    assert len(claude.asked) == 2
    assert written(claude.asked[0]) == ["Old question"]
    assert len(claude.asked[1]) == 1 and written(claude.asked[1]) == ["New question"]


def test_cost_answers_without_asking_claude(parts):
    bot, claude, rssignal, _ = parts
    bot.handle(GROUP, [message("Hi")])
    bot.handle(GROUP, [message("/cost")])
    assert len(claude.asked) == 1
    assert rssignal.texts()[-1].startswith("Today: $0.00, 1 answer,")


def test_other_slash_words_go_to_claude(parts):
    bot, claude, _, _ = parts
    bot.handle(GROUP, [message("/weather tomorrow?")])
    assert written(claude.asked[0]) == ["/weather tomorrow?"]


def test_an_api_error_is_said_and_the_question_kept(parts):
    bot, claude, rssignal, clock = parts
    claude.answers = [ClaudeFailed("rate limit, try again in a minute"), answer()]
    bot.handle(GROUP, [message("Are you there?")])
    assert rssignal.texts() == ["Claude didn't answer: rate limit, try again in a minute"]
    clock.now += 60
    bot.handle(GROUP, [message("Hello?")])
    second = claude.asked[1]
    assert len(second) == 1
    assert written(second) == ["Are you there?", "Hello?"]
    assert rssignal.texts()[-1] == "Hello!"


def test_a_refusal_is_said_and_the_question_dropped(parts):
    bot, claude, rssignal, _ = parts
    claude.answers = [answer("Hi"), answer("", content=[], refused="cyber", stop_reason="refusal"), answer("Sure")]
    bot.handle(GROUP, [message("Hi")])
    bot.handle(GROUP, [message("Something declined")])
    assert rssignal.texts()[-1] == "Claude declined to answer that (cyber). Try asking differently."
    bot.handle(GROUP, [message("Something else")])
    third = claude.asked[2]
    assert [m["role"] for m in third] == ["user", "assistant", "user"]
    assert written(third) == ["Something else"]


def test_a_long_answer_is_sent_in_pieces(parts):
    bot, claude, rssignal, _ = parts
    long = "\n\n".join(f"Paragraph {i}. " + "word " * 150 for i in range(5))
    claude.answers = [answer(long)]
    bot.handle(GROUP, [message("Tell me a lot")])
    assert len(rssignal.sent) > 1
    assert all(len(m.encode()) <= 2000 for m in rssignal.texts())
    assert rssignal.texts()[1].startswith("Paragraph")


def test_a_cut_off_answer_says_so(parts):
    bot, claude, rssignal, _ = parts
    claude.answers = [answer("Half", stop_reason="max_tokens")]
    bot.handle(GROUP, [message("Hi")])
    assert rssignal.texts()[-1].endswith("(Cut off: the answer was too long.)")


def test_every_answer_is_in_the_ledger(parts, tmp_path):
    bot, _, _, _ = parts
    bot.handle(GROUP, [message("Hi")])
    (line,) = bot.ledger.lines()
    assert line["group"] == GROUP and line["input_tokens"] == 100 and line["cost"] > 0


def test_a_conversation_survives_a_restart(parts, tmp_path):
    bot, claude, _, clock = parts
    bot.handle(GROUP, [message("Remember 7")])
    again = Conversations(str(tmp_path / "conversations.json"), idle_minutes=20)
    assert [m["role"] for m in again.messages(GROUP)] == ["user", "assistant"]


def test_a_failing_thread_does_not_silence_the_group(parts):
    bot, claude, rssignal, _ = parts
    claude.answers = [RuntimeError("bug"), answer()]
    bot.receive(message("One"))
    assert bot.wait(5)
    bot.receive(message("Two"))
    assert bot.wait(5)
    assert rssignal.texts() == ["Hello!"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/new", ("new", "")),
        ("  /Cost  ", ("cost", "")),
        ("/new\nhello", ("new", "hello")),
        ("/newer things", ("", "/newer things")),
        ("say /new", ("", "say /new")),
    ],
)
def test_commands(text, expected):
    assert command(text) == expected


# --- photos and styles ---------------------------------------------------------

JPEG = "/9j/2Q=="


def photo(**extra) -> dict:
    return {"id": "p.jpg", "content_type": "image/jpeg", "filename": "", "caption": "", "data": JPEG, **extra}


def test_a_photo_goes_to_claude_as_an_image(parts):
    bot, claude, _, _ = parts
    bot.handle(GROUP, [{**message(""), "attachments": [photo()]}, message("What is this?")])
    _, image, text = claude.asked[0][-1]["content"]
    assert image == {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": JPEG}}
    assert text == {"type": "text", "text": "What is this?"}


def test_what_claude_cannot_see_is_named(parts):
    bot, claude, _, _ = parts
    video = {"id": "v.mp4", "content_type": "video/mp4", "filename": "clip.mp4"}
    huge = photo(data="A" * (8 * 1024 * 1024))
    bot.handle(GROUP, [{**message("look"), "attachments": [video, huge]}])
    texts = [b["text"] for b in claude.asked[0][-1]["content"][1:]]
    assert texts == [
        "[They sent something you can't see: clip.mp4.]",
        "[They sent a photo too large for you to see (image/jpeg).]",
        "look",
    ]


def test_new_with_a_photo_starts_with_the_photo(parts):
    bot, claude, rssignal, _ = parts
    bot.handle(GROUP, [message("First")])
    bot.handle(GROUP, [{**message("/new"), "attachments": [photo()]}])
    assert "New conversation." not in rssignal.texts()
    assert len(claude.asked[1]) == 1
    assert claude.asked[1][0]["content"][1]["type"] == "image"


def test_claudes_answer_is_styled_and_the_bots_own_lines_are_not(parts):
    bot, claude, rssignal, _ = parts
    claude.answers = [answer("**Yes.**"), ClaudeFailed("rate limit, try again in a minute")]
    bot.handle(GROUP, [message("Hi")])
    bot.handle(GROUP, [message("/cost")])
    bot.handle(GROUP, [message("Again")])
    assert rssignal.styled == [True, False, False]


def test_a_paused_answer_keeps_every_part(parts):
    bot, claude, _, clock = parts
    searching = [{"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}}]
    final = [{"type": "text", "text": "Found it."}]
    claude.answers = [answer("Found it.", turns=[searching, final]), answer()]
    bot.handle(GROUP, [message("Search")])
    clock.now += 60
    bot.handle(GROUP, [message("Thanks")])
    assert [m["role"] for m in claude.asked[1]] == ["user", "assistant", "assistant", "user"]
    assert claude.asked[1][1]["content"] == searching
