# Slack Skill for Claude Code

A [Claude Code](https://claude.ai/code) skill that enables interaction with the
Slack Web API. It mirrors the tool surface of the
[`@modelcontextprotocol/server-slack`](https://www.npmjs.com/package/@modelcontextprotocol/server-slack)
MCP server as a self-contained Python CLI — no MCP server required.

## Features

- **Names, not just IDs**: Pass a channel name (`#releases`) or a user
  name/email to any command — the script resolves it to an ID internally, with
  no extra lookup step
- **Messaging**: Post messages to channels and reply within threads
- **Reactions**: Add emoji reactions to messages
- **Reading**: Fetch recent channel history and full thread replies
- **Search**: Find messages across the whole workspace in one call — by mention,
  sender, channel, or date — instead of paging history channel by channel
- **Channels**: List public channels, or a predefined set via `SLACK_CHANNEL_IDS`
- **Users**: List workspace users and fetch detailed user profiles
- **Robust transport**: Uses `curl` by default, falls back to stdlib `urllib`
- **Correct success detection**: Treats Slack's `ok: false` (returned with HTTP 200) as an error

## Installation

```bash
npx skills add https://github.com/kima92/agents-setup --skill slack
```

Or copy the `slack` folder to `~/.claude/skills/` (user level) or
`.claude/skills/` (project level).

## Configuration

Set the following environment variables:

```bash
export SLACK_BOT_TOKEN="xoxb-..."       # Bot user OAuth token (required)
export SLACK_TEAM_ID="T0123456789"      # Workspace ID (for listing commands)
export SLACK_CHANNEL_IDS="C0123,C0456"  # Optional: restrict list-channels to these
export SLACK_USER_TOKEN="xoxp-..."      # Optional: user token for search-messages
```

Create a Slack app and bot token at <https://api.slack.com/apps>. Grant the bot
scopes appropriate to what you run, e.g. `channels:read`, `channels:history`,
`chat:write`, `reactions:write`, `users:read`, `users.profile:read`. For
name/email resolution, add `groups:read` (private-channel names) and
`users:read.email` (lookup by email). Invite the bot to any channel it needs to
post into or read.

`search-messages` is the exception to the bot-token rule: Slack's search API
rejects bot tokens, so it needs a **user** token (`xoxp-…`) with `search:read`
in `SLACK_USER_TOKEN`. Everything else uses the bot token.

## Requirements

- Python 3.6+ (standard library only)
- `curl` (used by default; the script automatically falls back to Python's
  stdlib `urllib` when `curl` is not on `PATH`)

## Usage

Once installed, Claude Code will automatically use this skill when you ask about
Slack operations. You can refer to channels and people by name — Examples:

- "Post 'deploy is done' to the #releases channel"
- "What are the last 20 messages in #incidents?"
- "Find the last 20 mentions of jane@example.com across all channels"
- "Reply in that thread that I'm looking into it"
- "React with :eyes: to the latest message"
- "List the public channels in the workspace"
- "What's jane@example.com's Slack profile?"

## Available Commands

The skill provides a CLI tool at `scripts/slack_api.py`:

`--channel` takes a name (`#releases` or `releases`) or an ID (`C…`); `--user`
takes an ID (`U…`), an email, or a name.

### Channels

```bash
# List public channels (or SLACK_CHANNEL_IDS when configured)
python3 scripts/slack_api.py list-channels --limit 50

# Recent messages in a channel (by name)
python3 scripts/slack_api.py get-history --channel "#releases" --limit 20

# All replies in a thread (thread-ts = parent message ts)
python3 scripts/slack_api.py get-thread-replies --channel "#incidents" --thread-ts 1715000000.123456

# Make the bot join a public channel (so it can read/post there)
python3 scripts/slack_api.py join-channel --channel "#monitor-infra"
```

Any channel-scoped call (reads, posts, reactions, edits, deletes) recovers
automatically when the bot isn't in the channel: it **self-joins the public
channel and retries** (`conversations.join`, needs `channels:join`). If the
channel is **private** (a bot can't self-join), *reads* fall back to
`SLACK_USER_TOKEN` (needs the `*:history` scopes), while *writes* raise a clear
"invite the bot" error. `join-channel` does the join explicitly. A private
channel always needs a human `/invite` for the bot to post.

### Messages

```bash
# Post a message (inline text)
python3 scripts/slack_api.py post-message --channel "#releases" --text "Hello team"

# Post long/multi-line text from a file ('-' for stdin)
python3 scripts/slack_api.py post-message --channel "#releases" --text-file /tmp/notes.md

# Reply in a thread
python3 scripts/slack_api.py reply-thread --channel "#incidents" \
  --thread-ts 1715000000.123456 --text "On it."

# Add a reaction (emoji name without colons)
python3 scripts/slack_api.py add-reaction --channel "#releases" \
  --timestamp 1715000000.123456 --reaction thumbsup
```

### Users

```bash
# List workspace users
python3 scripts/slack_api.py list-users --limit 200

# Get a user's detailed profile (by ID, email, or name)
python3 scripts/slack_api.py get-user-profile --user U0123456789
python3 scripts/slack_api.py get-user-profile --user jane@example.com
```

### Search (needs `SLACK_USER_TOKEN`)

```bash
# Last 20 messages mentioning a person, across the whole workspace
python3 scripts/slack_api.py search-messages --mentions jane@example.com --count 20

# Messages from a person in a channel since a date
python3 scripts/slack_api.py search-messages --from "Jane Doe" --in "#incidents" --after 2026-06-01

# Free text + raw Slack operators
python3 scripts/slack_api.py search-messages --query "timeout exception" --in "#errors" --sort score
```

Filters (`--mentions`, `--from`, `--to`, `--in`, `--after`, `--before`, `--on`)
are resolved to IDs and combined into one Slack query; matches come back under
`messages.matches[]` with a `permalink` each.

## API Reference

See [references/api_endpoints.md](references/api_endpoints.md) for detailed Slack
Web API method documentation, including the `ok`/`error` envelope and pagination.
