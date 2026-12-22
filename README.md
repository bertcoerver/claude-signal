# claude-signal

Talk with Claude in a Signal group. A Home Assistant add-on that sits beside
[rssignal](https://github.com/bertcoerver/rssignal): rssignal passes on every
message written in the group (its `listen` option), this asks Claude for an
answer and sends it back through rssignal's `/api/send`.

```
you ──Signal──▶ rssignal ──POST /message──▶ claude-signal ──▶ Claude API
    ◀─Signal── rssignal ◀── /api/send ─────┘
```

A second group can be for studying flashcards: Claude asks the cards that are
due, records the answers and keeps the schedule, with a study database as its
tools.

Setting it up under Home Assistant: [addon/DOCS.md](addon/DOCS.md).

## How it works

- **`server.py`**: `POST /message` checks the token and the sender, queues the
  message and answers 202 at once.
- **`bot.py`**: a queue and a thread per group. What arrives while Claude is
  answering is taken together as the next turn, photos as image blocks. `/new`
  and `/cost` are handled here; "typing…" is shown, and sent again every 10
  seconds, while Claude thinks. Answers go out with `"text_mode": "styled"`, so
  rssignal turns `**bold**` and the like into Signal's text styles.
- **`choices.py`**: the model and effort a group chose with `/model` and
  `/effort`, in `groups.json`, and the group description that names them (set
  through rssignal's `/api/group`).
- **`conversations.py`**: one conversation per group in `conversations.json`,
  dropped after `idle_minutes` without a message. Answers are kept as the whole
  `content` the API returned.
- **`claude.py`**: the request. A fixed system prompt (the date and time go in
  front of each user turn instead, so the prompt cache keeps working),
  top-level `cache_control`, `effort` from the options, server-side refusal
  fallbacks (`fallbacks: "default"`), and with `web` on the web search and web
  fetch server tools; a turn that pauses while searching is resumed.
- **`study.py`**: the study database (SQLite): the cards, loaded from deck
  files (`raw/*.json`), their progress, every answer, and the rules for new
  cards and rescheduling (SM-2), set per deck or group of decks, with a log of
  every change and its reason. `claude-signal study` looks at one from a shell.
- **`flashcards.py`**: the Flashcards group: its instructions, its tools
  (due cards, show a card, record an answer, the rules, statistics), the deck
  files loaded again when they change, and each card's picture or sound sent
  after the question. `claude.py` runs the tools: each `tool_use` is answered
  with its `tool_result` and the request sent again.
- **`pieces.py`**: an answer over 2000 bytes, rssignal's limit, cut into several
  messages between paragraphs or sentences.
- **`usage.py`**: tokens and an estimated price per answer in `usage.jsonl`, for
  `/cost`.

## Running it elsewhere

```sh
python3.13 -m venv .venv
.venv/bin/pip install -e '.[dev]'
export ANTHROPIC_API_KEY=...
export CLAUDE_SIGNAL_RSSIGNAL_URL=http://rssignal.local:8099
export CLAUDE_SIGNAL_RSSIGNAL_TOKEN=...       # rssignal's api_token
export CLAUDE_SIGNAL_TOKEN=...                # rssignal's listen_token
export CLAUDE_SIGNAL_ALLOWED_SENDERS=+31600000000
export CLAUDE_SIGNAL_DATA=./data
.venv/bin/claude-signal serve --port 8098
```

Also `CLAUDE_SIGNAL_MODEL`, `CLAUDE_SIGNAL_EFFORT`, `CLAUDE_SIGNAL_IDLE_MINUTES`,
`CLAUDE_SIGNAL_WEB`, `CLAUDE_SIGNAL_FLASHCARDS_GROUP` and `CLAUDE_SIGNAL_FLASHCARDS_DIR`;
see `settings.py`.

## Tests

```sh
make test
```

The tests use a fake Claude and a fake rssignal, so they cost nothing and need
no network.

## Releasing the add-on

`make addon-release VERSION=x.y.z` runs the "Release add-on" workflow: tests,
images for aarch64 and amd64 on ghcr.io, then the version bump that makes Home
Assistant offer the update. The ghcr.io packages must be public for Home
Assistant to pull them.
