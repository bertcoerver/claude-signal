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
| `log_level` | `debug` also logs every request this add-on gets. |

## What is kept

In the add-on's `/data`, so Home Assistant's backups include it:

- `groups.json`: the model and effort each group chose, and the description
  last given to it.
- `conversations.json`: the conversation of each group, until it goes quiet,
  photos included.
- `usage.jsonl`: one line per answer with its token counts and estimated
  price, for `/cost`. Nothing of what was said.

What you write in the group is sent to the Claude API to be answered; the
Console's data and privacy settings say how Anthropic keeps it.
