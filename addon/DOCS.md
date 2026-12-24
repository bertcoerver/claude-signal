# Claude in Signal

Talk with Claude in a Signal group. Every message written in the group is
answered by Claude, with "typing…" showing while it thinks. A conversation lasts
as long as the messages stay on the screen: set the group's disappearing
messages to 20 minutes, and after 20 quiet minutes the next message starts a new
conversation.

This add-on doesn't talk to Signal itself. The **rssignal** add-on does: it
passes on every message of the group to this add-on, and sends the answers
back. rssignal 0.13.0 is enough for text; photos and text styles need 0.14.0,
and the group description that shows the model needs 0.14.2.

```
you ──Signal──▶ rssignal ──every message in "Claude"──▶ Claude in Signal ──▶ Claude API
    ◀─Signal── rssignal ◀──────── /api/send ───────────┘
```

## Setting it up

1. **An API key.** In the [Claude Console](https://platform.claude.com), make a
   workspace for this add-on, give it a monthly spend limit (say $10) and
   create an API key in it. The limit is what keeps a runaway conversation from
   costing more than you meant.
2. **The group.** In rssignal's panel, create a group named `Claude` (rssignal
   adds its `members`), or create it on your phone with rssignal's number in
   it. Set disappearing messages to 20 minutes. Then refresh the groups in
   rssignal's panel, so it knows the name.
3. **Two tokens.** Make up two long random strings: one for rssignal to send
   with the messages, and one, rssignal's `api_token`, for this add-on to send
   answers with. If rssignal already has an `api_token`, use that one.
4. **This add-on's options:**
   ```yaml
   api_key: <the key from step 1>
   rssignal_url: http://<rssignal's hostname>:8099
   rssignal_token: <rssignal's api_token>
   token: <the other string>
   allowed_senders:
     - "+31600000000"   # your own number
   ```
   rssignal's hostname is on its **Info** page, something like
   `a67c9053-rssignal`. Start the add-on; the log says where it listens.
5. **rssignal's options:**
   ```yaml
   listen:
     - group: Claude
       url: http://<this add-on's hostname>:8098/message
   listen_token: <the same string as `token` above>
   api_token: <the same string as `rssignal_token` above>
   ```
   This add-on's hostname is on its **Info** page, something like
   `1a2b3c4d-claude-signal`. Restart rssignal; its log names the group it
   listens to.
6. Write something in the group.

## In the group

- Write as you would to anyone. Several messages in a row, sent while Claude
  is still answering, are answered together.
- **`/new`** forgets the conversation now. Anything after it on the same
  message starts the new one: `/new what's a good name for a cat?`
- **`/cost`** says what the answers cost today and this month. It's an
  estimate from the token counts at list prices; the Console has the real bill.
- **`/model`** says which model answers here; `/model opus` (or `sonnet`,
  `haiku`, `fable`, or a full model id) changes it, and `/model default` goes
  back to the `model` option. A new model starts a new conversation.
- **`/effort`** says how hard Claude thinks; `/effort high` (or `low`,
  `medium`, `xhigh`, `max`, `default`) changes it, keeping the conversation.
  Higher effort is slower and costs more.
- The group's **description** says what is set, such as "Claude Sonnet 5.5 ·
  effort low · web on", and is changed when you change it (Signal shows a line
  in the chat when it does). The choice is kept across restarts.
- **`/help`** lists the commands.
- **Photos** you send go to Claude with your message, so you can ask what's in
  one. Videos, voice notes and other files it can't see; it's told you sent
  one.
- Answers can use **bold**, *italic*, ~~strikethrough~~ and `monospace`, shown
  as Signal's own styles.
- With `web` on, Claude searches the web and reads pages when a question needs
  it: news, the weather, opening hours, a link you paste. A search costs $0.01
  besides the tokens, and an answer makes at most five; `/cost` counts them.
- A long answer arrives as several messages, because rssignal sends at most
  2000 bytes per message.
- If Claude can't answer (a rate limit, the spend limit, the API being down),
  the group gets a line saying so. Your question is kept: the next message you
  write gets an answer to both.
- "typing…" shows while Claude answers, if your phone shows typing indicators
  at all (Signal → Settings → Privacy → Typing indicators: off there hides
  everyone's). If it still doesn't show, this add-on's log says why.

Claude can't set reminders or write later: it only ever answers. It knows the
date and time, and your Signal name, because each message is sent to it with
them; with `web` on, searches use your timezone to find local results.

## The Flashcards group

A second group, where Claude studies your flashcards with you: it asks the
cards that are due, judges your answers, and reschedules each card by how it
went. The cards and their progress are in a database in this add-on's `/data`.

Setting it up, once the Claude group works:

1. **The cards.** Over Samba (the **Samba share** add-on), make a folder
   `flashcards` in the `share` folder, and put in it:
   ```
   share/flashcards/decks/<deck>/raw/<deck name>.json    the cards
   share/flashcards/content/…                           their pictures and sounds
   ```
   The decks folder is the one the flashcards scripts write (only the `raw`
   folders are read); `content` holds the files the questions name, such as
   `content/birds/birds-001.mp3/sound.mp3` for
   `<SOUND="birds/birds-001.mp3/sound.mp3">`. Copy them again after adding
   cards: the add-on loads any deck file that changed before it answers, and
   the cards it has keep their progress.
2. **The group.** Create a group named `Flashcards` as you did the Claude group,
   set its disappearing messages to 20 minutes, and refresh the groups in
   rssignal's panel.
3. **rssignal's options:** a second entry under `listen`, to the same address:
   ```yaml
   listen:
     - group: Claude
       url: http://<this add-on's hostname>:8098/message
     - group: Flashcards
       url: http://<this add-on's hostname>:8098/message
   ```
   This add-on's `flashcards_group` option is `Flashcards` already; it names
   the group to study in. Restart this add-on (its log says how many cards it
   loaded), then rssignal.
4. Write "hi" in the group.

Nothing comes in by itself at first. Tell Claude what you want to study and
how fast ("start with the bird names, three a day"), and it sets that up. It
can change any of the rules, when you ask or when it sees a reason:

- **New cards** come in each day, as many as you agreed per deck or group of
  decks, and none while too many cards are still being learned (10 by
  default), so a hard deck doesn't bury you. They come in the order of the
  deck file, or at random for a deck you ask that of ("draw the countries at
  random").
- **After an answer** a card comes back sooner or later by how it went, as in
  SM-2: wrong in 15 minutes, hard a little later than last time, good later by
  the card's ease, easy later still.
- **A single card** can be moved, made new again, held back, or given a note
  (what you confuse it with, a mnemonic) that Claude reads when it asks it.

Every change to the rules is kept with its reason, so Claude can tell you
later why something is set the way it is. A card's picture or sound is sent
right after Claude's question. `/new`, `/cost`, `/model` and `/effort` work
here too.

## Options

| Option | What it does |
| --- | --- |
| `api_key` | The Claude API key. Required. |
| `rssignal_url` | Where rssignal is: `http://<hostname>:8099`. Required. |
| `rssignal_token` | rssignal's `api_token`, for sending answers and "typing…". |
| `token` | What rssignal must send with each message: its `listen_token`. Empty: anything on Home Assistant's network may post messages here. |
| `allowed_senders` | The numbers whose messages are answered. A message from anyone else is ignored, and the log names the number. Empty: nobody is answered. |
| `model` | `claude-sonnet-5-5` unless you want another. |
| `effort` | How much Claude thinks before answering: `low` (quick and cheap, fine for chat) up to `max`. |
| `idle_minutes` | Quiet minutes after which a conversation starts over. Match the group's disappearing-messages timer. |
| `web` | Web search and web fetch. On by default; off, Claude says it can't look things up. Changing it (or `model`) starts every conversation over. |
| `flashcards_group` | The group where Claude studies your flashcards (see above). Empty: none. |
| `log_level` | `debug` also logs every request this add-on gets. |

## What is kept

In the add-on's `/data`, so Home Assistant's backups include it:

- `groups.json`: the model and effort each group chose, and the description
  last given to it.
- `conversations.json`: the conversation of each group, until it goes quiet,
  photos included.
- `usage.jsonl`: one line per answer with its token counts and estimated
  price, for `/cost`. Nothing of what was said.
- `study.db`: the flashcards, their progress, every answer you gave, and the
  rules, with every change to them. From the add-on's files it can be read with
  `claude-signal study --db study.db summary` on any computer with this
  package.

What you write in the group is sent to the Claude API to be answered; the
Console's data and privacy settings say how Anthropic keeps it.
