---
name: slack
description: This skill enables interaction with the Slack Web API. Use when the user wants to post a message or thread reply to a Slack channel, DM a user, read recent channel or thread history, search messages across the workspace (e.g. find mentions of a person, messages from someone, or activity in a channel over a date range), list channels or workspace users, look up a user's profile, or add an emoji reaction to a message. Trigger this whenever the user mentions Slack, a Slack channel, posting/sending/reading/searching Slack messages, Slack threads, or Slack users — even if they don't name the API explicitly. For finding messages across channels, prefer this skill's search over reading channel history one by one.
---

# Slack

This skill provides tools for interacting with Slack's Web API. It mirrors the
tool surface of the `@modelcontextprotocol/server-slack` MCP server as a
self-contained Python CLI, so you can post and read messages, manage reactions,
and look up channels and users without an MCP server running.

## Prerequisites

The following environment variables must be set:

- `SLACK_BOT_TOKEN` — Bot user OAuth token (starts with `xoxb-`). **Required.**
- `SLACK_TEAM_ID` — Workspace/team ID (starts with `T`). Used to scope channel
  and user listing; required by `list-channels` and `list-users`.
- `SLACK_CHANNEL_IDS` — *Optional.* Comma-separated channel IDs. When set,
  `list-channels` returns exactly these channels (resolved via
  `conversations.info`) instead of listing the whole workspace.
- `SLACK_USER_TOKEN` — *Optional.* A **user** OAuth token (`xoxp-…`). Required
  by `search-messages` (needs `search:read`); also used as the read fallback for
  `get-history`/`get-thread-replies` in channels the bot isn't in (needs the
  `*:history` scopes — see "Reading channels the bot isn't in" below).
- `SLACK_WRITE_AS` — *Optional.* `bot` (default) or `user`. With `user`, every
  write (post, reply, edit, delete, DM, file upload, reaction) goes out with
  `SLACK_USER_TOKEN`, so it appears under the user's own name; the user token
  then needs `chat:write`, `im:write`, `files:write`, `reactions:write` (and
  `users:read.email` to address people by email). The global flag
  `--as bot|user`, placed before the command
  (`slack_api.py --as bot post-message …`), overrides it for one call. Messages
  sent as the user speak for them: show the text to the user before sending.

The bot token needs scopes appropriate to the operations you run — typically
`channels:read`, `channels:history`, `chat:write`, `reactions:write`, and
`users:read`. Attaching files (the `--file` option on
`post-message`/`reply-thread`) additionally needs `files:write`. DMing a user
(the `--user` option) needs `im:write`. `get-user-profile` needs
`users.profile:read`. `search-messages` needs `search:read` on the **user**
token (`SLACK_USER_TOKEN`). For name/email resolution (below), `groups:read`
lets it resolve private-channel names and `users:read.email` lets it resolve a
user by email.

No third-party Python libraries are needed. The script talks to the API with
`curl` by default (capturing the HTTP status via `-w "%{http_code}"`) and
automatically falls back to Python's stdlib `urllib` when `curl` is unavailable.

## Names instead of IDs — pass them directly

Slack's APIs work in IDs (`C…` for channels, `U…` for users), but you usually
know a **name**. You don't need a separate lookup step: pass a channel name or a
user name/email straight to any command and the script resolves it for you.

- `--channel` accepts a channel **name** (`#releases` or `releases`) **or** an
  ID (`C0123456789`). Names are matched via `conversations.list` (public, plus
  private channels when the token allows).
- `--user` accepts a user **ID** (`U…`), an **email**, or a **name** (username,
  display name, or real name). Emails use `users.lookupByEmail`; names are
  matched against `users.list`.

Detection is automatic — Slack IDs are uppercase with fixed prefixes while names
are lowercase, so the script can tell them apart and only paginates when a name
was actually given. When a name resolves, the chosen ID is noted on stderr
(stdout stays clean JSON). If a name is ambiguous or not found, you get a clear
error rather than a wrong-target post; fall back to an email or the `U…`/`C…` id.

## A note on Slack's success/error model

Unlike typical REST APIs, Slack returns **HTTP 200 even when a call fails** and
signals the real outcome with an `ok` boolean in the JSON body (with an `error`
slug like `channel_not_found` or `not_in_channel` when `ok` is false). The
script handles this for you: it raises an error whenever `ok` is false, so a
zero exit code and JSON output mean the call genuinely succeeded.

## Available Commands

The `~/.claude/skills/slack/scripts/slack_api.py` script provides a CLI for Slack Web API operations.
Execute it with Python 3:

```bash
python3 ~/.claude/skills/slack/scripts/slack_api.py <command> [options]
```

### Channel Commands

| Command | Description | Slack method |
|---------|-------------|--------------|
| `list-channels` | List public channels (or predefined channels) | `conversations.list` / `conversations.info` |
| `get-history` | Get recent messages from a channel | `conversations.history` |
| `get-thread-replies` | Get all replies in a thread | `conversations.replies` |
| `join-channel` | Make the bot join a public channel | `conversations.join` |

### Message Commands

| Command | Description | Slack method |
|---------|-------------|--------------|
| `post-message` | Post a message to a channel, or DM a user via `--user` (optionally attach files via `--file`) | `chat.postMessage` / `conversations.open` / `files.*` |
| `reply-thread` | Reply to a message thread in a channel or DM (optionally attach files via `--file`) | `chat.postMessage` / `conversations.open` / `files.*` |
| `edit-message` | Edit the text of an existing message | `chat.update` |
| `delete-message` | Delete a message by timestamp | `chat.delete` |
| `add-reaction` | Add a reaction emoji to a message | `reactions.add` |

When `--file` is used, the upload goes through Slack's three-step external
upload flow (`files.getUploadURLExternal` → stream bytes → `files.completeUploadExternal`)
and the message text rides along as the file's comment.

### User Commands

| Command | Description | Slack method |
|---------|-------------|--------------|
| `list-users` | List workspace users with basic profiles | `users.list` |
| `get-user-profile` | Get a specific user's detailed profile | `users.profile.get` |

### Search Commands

| Command | Description | Slack method |
|---------|-------------|--------------|
| `search-messages` | Search messages across the whole workspace in one call | `search.messages` |

## Command Usage Examples

### List Channels

```bash
# List public channels (or SLACK_CHANNEL_IDS when configured)
python3 ~/.claude/skills/slack/scripts/slack_api.py list-channels

# Limit results and paginate
python3 ~/.claude/skills/slack/scripts/slack_api.py list-channels --limit 50
python3 ~/.claude/skills/slack/scripts/slack_api.py list-channels --cursor dXNlcjpVMDYxTkZUVDI=
```

`limit` is capped at 200 (Slack's per-page maximum). When more results exist,
the response includes `response_metadata.next_cursor` — pass it as `--cursor`
to fetch the next page.

### Read Channel History

```bash
# By name (resolved automatically) — most recent 10 messages (default)
python3 ~/.claude/skills/slack/scripts/slack_api.py get-history --channel "#releases"

# By ID, most recent 50 messages
python3 ~/.claude/skills/slack/scripts/slack_api.py get-history --channel C0123456789 --limit 50
```

### Read a Thread

```bash
# A thread is identified by its parent message's ts
python3 ~/.claude/skills/slack/scripts/slack_api.py get-thread-replies \
  --channel "#incidents" --thread-ts 1715000000.123456
```

### Acting in channels the bot isn't in (automatic recovery)

A bot can only read or post in channels it has joined, so every channel-scoped
call (`get-history`, `get-thread-replies`, `post-message`, `reply-thread`,
`add-reaction`, `edit-message`, `delete-message`, file shares) can fail with
`not_in_channel`. The skill recovers automatically — you don't have to pre-join:

1. **Self-join + retry.** On `not_in_channel`/`channel_not_found` it calls
   `conversations.join` for that channel and re-runs the original operation as
   the bot. This is the universal path and works for reads *and* writes.
   Requires `channels:join`, and works for **public** channels only.
2. **User-token read fallback.** If the join fails because the channel is
   **private** (a bot can't self-join one), a *read* transparently retries with
   `SLACK_USER_TOKEN` — a user token is usually a member of far more channels.
   This needs the history scopes `channels:history`, `groups:history`,
   `mpim:history`, `im:history` on that token. Writes do **not** use the user
   token (acting as the user would be the wrong identity); a write into a
   private channel the bot isn't in raises a clear "invite the bot" error.

Both steps log what they did on stderr (`Bot wasn't in C…; joined it and
retried.` / `Couldn't self-join …; retrying with the user token.`), so stdout
stays clean JSON. **Note the side effect:** auto-join makes the bot a member of
the channel (and Slack may show a "joined" event) — intended, but worth knowing.

You can also join explicitly:

```bash
python3 ~/.claude/skills/slack/scripts/slack_api.py join-channel --channel "#monitor-infra"
```

For a **private** channel a human must invite the bot (`/invite @yourbot`); the
user-token read fallback is the only no-human path there.

### Post a Message

```bash
# By channel name (no lookup step needed)
python3 ~/.claude/skills/slack/scripts/slack_api.py post-message \
  --channel "#releases" --text "Deploy finished :white_check_mark:"

# Long/multi-line text from a file (use - for stdin)
python3 ~/.claude/skills/slack/scripts/slack_api.py post-message --channel "#releases" --text-file /tmp/release-notes.md

cat <<'EOF' | python3 ~/.claude/skills/slack/scripts/slack_api.py post-message --channel C0123456789 --text-file -
Release 1.2.3 is live.
- fixed the thing
- improved the other thing
EOF
```

`--channel` accepts a channel name (`#releases` or `releases`) or an ID (`C…`).

**Markdown is auto-converted to Slack mrkdwn** whenever text comes from
`--text-file` (including stdin). Slack's flavour differs from CommonMark — links
are `<url|text>` not `[text](url)`, bold is `*single*` not `**double**`, italic
is `_underscore_`, strikethrough is `~single~`, and ATX `#` headers become bold —
so files authored in standard markdown (release notes, changelogs) render
correctly instead of showing literal `**` / `[](…)`. Inline code and fenced code
blocks are left untouched. This applies to `post-message`, `reply-thread`, and
`edit-message`. Pass `--no-markdown` to send the file verbatim, and note that
inline `--text` is never converted (send Slack mrkdwn directly there).

### Send a Direct Message (DM)

You cannot post to a user directly — a DM first opens an IM channel
(`conversations.open`), then posts into it. The skill does both for you when you
use `--user` instead of `--channel`:

```bash
# DM a user by email, name, or U… ID
python3 ~/.claude/skills/slack/scripts/slack_api.py post-message \
  --user "jane@example.com" --text "Heads up — your deploy is live :rocket:"

python3 ~/.claude/skills/slack/scripts/slack_api.py post-message --user U0123456789 --text "ping"
```

`--user` and `--channel` are mutually exclusive (exactly one is required). As a
safety net, if you pass a value that's clearly a user (a `U…` ID or an email) to
`--channel`, the skill detects it and sends a DM anyway rather than failing with
"no channel named …". `--user` works with `--file` (attach to a DM) and on
`reply-thread` too. Requires the `im:write` scope.

### Attach a File

```bash
# Post a message with a file attached (text becomes the file's comment)
python3 ~/.claude/skills/slack/scripts/slack_api.py post-message \
  --channel "#releases" --text "Latest test output" --file /tmp/tests.txt

# Attach multiple files (repeat --file); --text is optional with attachments
python3 ~/.claude/skills/slack/scripts/slack_api.py post-message \
  --channel "#releases" --file /tmp/a.log --file /tmp/b.log

# Attach a file inside a thread reply
python3 ~/.claude/skills/slack/scripts/slack_api.py reply-thread \
  --channel "#incidents" --thread-ts 1715000000.123456 \
  --text "Profile attached" --file /tmp/profile.json
```

Requires the `files:write` scope. The upload streams the file's raw bytes, so
binary files work too.

### Reply in a Thread

```bash
python3 ~/.claude/skills/slack/scripts/slack_api.py reply-thread \
  --channel "#incidents" --thread-ts 1715000000.123456 \
  --text "On it — investigating now."
```

`thread_ts` is the timestamp of the **parent** message you're replying under
(the `ts` of the first message in the thread), not the reply's own timestamp.

### Edit a Message

```bash
# Replace the text of a message the bot authored (identified by its ts)
python3 ~/.claude/skills/slack/scripts/slack_api.py edit-message \
  --channel "#releases" --ts 1715000000.123456 --text "Deploy finished ✅ (v1.2.3)"

# New text can also come from a file or stdin (--text-file, '-' = stdin)
python3 ~/.claude/skills/slack/scripts/slack_api.py edit-message \
  --channel "#releases" --ts 1715000000.123456 --text-file /tmp/notes.md
```

### Delete a Message

```bash
# Delete a message the bot authored, by its ts
python3 ~/.claude/skills/slack/scripts/slack_api.py delete-message \
  --channel "#releases" --ts 1715000000.123456
```

A bot can only edit/delete its **own** messages. Note the file-share quirk: if
the message shared an uploaded file, `delete-message` removes the post but the
file lives on until `files.delete`; conversely deleting just the file leaves a
"This file was deleted" tombstone that `delete-message` then clears.

### Add a Reaction

```bash
# Emoji name without the surrounding colons
python3 ~/.claude/skills/slack/scripts/slack_api.py add-reaction \
  --channel "#releases" --timestamp 1715000000.123456 --reaction eyes
```

### List Users

```bash
python3 ~/.claude/skills/slack/scripts/slack_api.py list-users
python3 ~/.claude/skills/slack/scripts/slack_api.py list-users --limit 200 --cursor dXNlcjpVMDYxTkZUVDI=
```

### Get a User Profile

```bash
# By ID, email, or name — all accepted
python3 ~/.claude/skills/slack/scripts/slack_api.py get-user-profile --user U0123456789
python3 ~/.claude/skills/slack/scripts/slack_api.py get-user-profile --user jane@example.com
python3 ~/.claude/skills/slack/scripts/slack_api.py get-user-profile --user "Jane Doe"
```

### Search Messages

This is the right tool for any "find every message that …" question across the
workspace — mentions of a person, messages from someone, activity in a channel
over a date range. It hits Slack's search index once and returns matches from
**every channel the user token can see**, each with a `permalink`. The
convenience filters (`--mentions`, `--from`, `--to`, `--in`, `--after`,
`--before`, `--on`) are resolved to IDs and AND-ed into one Slack query, so you
rarely need to write raw operators.

```bash
# Last 20 messages that @-mention a person, anywhere in the workspace
python3 ~/.claude/skills/slack/scripts/slack_api.py search-messages --mentions jane@example.com --count 20

# Messages FROM a person in a specific channel since a date
python3 ~/.claude/skills/slack/scripts/slack_api.py search-messages --from "Jane Doe" --in "#incidents" --after 2026-06-01

# Free text plus operators, sorted by relevance
python3 ~/.claude/skills/slack/scripts/slack_api.py search-messages --query "timeout exception" --in "#errors" --sort score

# Raw Slack operators also work verbatim via --query
python3 ~/.claude/skills/slack/scripts/slack_api.py search-messages --query 'from:@jane "deploy failed" after:2026-06-20'
```

Results live under `messages.matches[]` (`text`, `user`, `username`, `ts`,
`channel.name`, `permalink`); `messages.paging` gives `total`/`pages` — pass
`--page` to walk further. Sort defaults to `timestamp` (newest first); use
`--sort score` for relevance.

**Requires `SLACK_USER_TOKEN`** (a `xoxp-…` user token with `search:read`).
Bot tokens cannot call `search.messages` — the command fails fast with a clear
message telling you to set it.

## Workflow Guidelines

### Posting into a channel

1. Pass the channel name straight to `post-message` (`--channel "#releases"`) —
   no separate `list-channels` step is needed. The response includes the new
   message's `ts`; keep it if you may want to reply in-thread or react next.

### Replying to or reacting to an existing message

1. Use `get-history` (or `get-thread-replies`) on the channel to find the
   target message and read its `ts`.
2. Use that `ts` as `--thread-ts` for `reply-thread` or `--timestamp` for
   `add-reaction`.

### Finding who said something

1. Messages carry a `user` ID. Pass it (or the person's email/name) to
   `get-user-profile` to get their details, or list everyone with `list-users`.

### Finding messages across channels (mentions, activity, keywords)

Reach for `search-messages` first — **don't** loop `get-history` over channel
after channel and `grep`. That brute-force pattern is slow (one call per
channel), misses anything past each channel's fetch window, and is blind to
channels the bot isn't a member of. One `search-messages` call covers the whole
workspace and returns permalinks.

```bash
# "Read the last 20 mentions of jane@example.com in all channels"
python3 ~/.claude/skills/slack/scripts/slack_api.py search-messages --mentions jane@example.com --count 20
```

If `SLACK_USER_TOKEN` truly isn't available, `search-messages` will say so; only
then fall back to targeted `get-history` on the specific channels that matter.

## Error Handling

The script outputs JSON for successful operations and writes error messages to
stderr (with a non-zero exit code) for failures. Common cases:

- **Configuration Error: Missing required environment variable: SLACK_BOT_TOKEN**
  — set the bot token (and `SLACK_TEAM_ID` for listing commands).
- **Slack API error … : not_in_channel** — handled automatically (self-join +
  retry; user-token read fallback for private channels). You'll only see this
  surface for a **write into a private channel the bot isn't in** — invite the
  bot (`/invite @yourbot`). It can also mean the bot lacks `channels:join`.
- **Slack API error … : channel_not_found** — wrong channel ID, or the bot
  can't see that channel.
- **Slack API error … : missing_scope** — the token lacks a required OAuth
  scope; the message names the scope that's `needed`.
- **Slack API error … : invalid_auth / token_revoked** — the bot token is
  wrong, expired, or revoked.
- **Slack API error on search.messages : not_allowed_token_type** — `search`
  was called with a bot token. Set `SLACK_USER_TOKEN` to a user token
  (`xoxp-…`) with `search:read`.

## Additional Reference

For detailed Slack Web API method documentation (parameters, response shapes,
pagination, and the `ok`/`error` envelope), see `references/api_endpoints.md`.
