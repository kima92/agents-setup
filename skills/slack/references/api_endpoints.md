# Slack Web API Methods Reference

Base URL: `https://slack.com/api`

This skill uses the same set of Slack Web API methods as the
`@modelcontextprotocol/server-slack` MCP server.

## Authentication

All requests authenticate with a bot user OAuth token via a bearer header:

```
Authorization: Bearer xoxb-...
```

GET methods take their arguments as URL query parameters. The two write methods
(`chat.postMessage`, `reactions.add`) send a JSON body with
`Content-Type: application/json; charset=utf-8`.

## The `ok` / `error` envelope

Every Slack response is a JSON object with a top-level `ok` boolean. Slack
returns **HTTP 200 even on logical failures**, so success must be judged by
`ok`, not the HTTP status:

```json
{ "ok": false, "error": "channel_not_found" }
```

On `missing_scope` failures, the response also includes a `needed` field naming
the required scope. The CLI raises an error whenever `ok` is false.

## Channel Methods

### List Channels

```
GET /conversations.list
```

**Query params:**
- `types` — comma-separated channel types (the skill uses `public_channel`)
- `exclude_archived` — `true` to skip archived channels
- `limit` — page size, max 200
- `team_id` — workspace ID to scope the listing
- `cursor` — pagination cursor (optional)

**Response (abridged):**
```json
{
  "ok": true,
  "channels": [
    { "id": "C0123456789", "name": "general", "is_channel": true, "num_members": 42 }
  ],
  "response_metadata": { "next_cursor": "dXNlcjpVMDYxTkZUVDI=" }
}
```

### Channel Info (predefined-channel mode)

```
GET /conversations.info
```

Used by `list-channels` when `SLACK_CHANNEL_IDS` is set: each id is resolved
individually.

**Query params:** `channel` — the channel ID.

### Channel History

```
GET /conversations.history
```

**Query params:**
- `channel` — channel ID (**required**)
- `limit` — number of messages (default 10 in this skill)

**Response (abridged):**
```json
{
  "ok": true,
  "messages": [
    { "type": "message", "user": "U0123456789", "text": "hello", "ts": "1715000000.123456" }
  ],
  "has_more": true,
  "response_metadata": { "next_cursor": "bmV4dF90czoxNTEyMDg1ODYxMDAwNTAw" }
}
```

### Thread Replies

```
GET /conversations.replies
```

**Query params:**
- `channel` — channel ID (**required**)
- `ts` — the **parent** message timestamp (**required**)

The first element of `messages` is the parent; the rest are replies.

**Acting in channels the bot isn't in (automatic).** Any channel-scoped method
can return `not_in_channel`/`channel_not_found` when the bot hasn't joined. The
CLI recovers centrally (in `_get`/`_post`): it first self-joins the channel
(`conversations.join`, public only, needs `channels:join`) and retries the
original call as the bot. If the channel is private, a *read* retries with
`SLACK_USER_TOKEN` (needs `channels:history`, `groups:history`, `mpim:history`,
`im:history`); a *write* re-raises with guidance to invite the bot. This covers
`conversations.history`/`replies`, `chat.postMessage`/`update`/`delete`,
`reactions.add`, and `files.completeUploadExternal` alike.

### Join Channel

```
POST /conversations.join
```

**Body:** `channel` — the channel ID.

Lets the **bot** add itself to a **public** channel (needs `channels:join`).
Slack does not support a bot self-joining a private channel — a member must
invite it. Idempotent.

## Message Methods

### Post Message

```
POST /chat.postMessage
```

**Body:**
```json
{ "channel": "C0123456789", "text": "Message text" }
```

For a threaded reply, include `thread_ts` (the parent message's `ts`):
```json
{ "channel": "C0123456789", "thread_ts": "1715000000.123456", "text": "Reply text" }
```

**Response (abridged):**
```json
{ "ok": true, "channel": "C0123456789", "ts": "1715000001.000200", "message": { "text": "...", "user": "U..." } }
```

The returned `ts` identifies the new message — use it to reply or react.

### Add Reaction

```
POST /reactions.add
```

**Body:**
```json
{ "channel": "C0123456789", "timestamp": "1715000000.123456", "name": "thumbsup" }
```

`name` is the emoji shortname **without** colons. Returns `{ "ok": true }`.

## User Methods

### List Users

```
GET /users.list
```

**Query params:**
- `limit` — page size, max 200
- `team_id` — workspace ID
- `cursor` — pagination cursor (optional)

**Response (abridged):**
```json
{
  "ok": true,
  "members": [
    { "id": "U0123456789", "name": "jdoe", "real_name": "Jane Doe", "is_bot": false }
  ],
  "response_metadata": { "next_cursor": "dXNlcjpVMEc5V0ZYTlo=" }
}
```

### Look Up User by Email

```
GET /users.lookupByEmail
```

**Query params:**
- `email` — the email address (**required**)

Used by the CLI to resolve a `--user` value that is an email. Requires the
`users:read.email` scope. Returns `{ "ok": true, "user": { "id": "U...", ... } }`.

### Get User Profile

```
GET /users.profile.get
```

**Query params:**
- `user` — user ID (**required**)
- `include_labels` — `true` to include custom field labels

**Response (abridged):**
```json
{
  "ok": true,
  "profile": {
    "real_name": "Jane Doe",
    "display_name": "jane",
    "email": "jane@example.com",
    "title": "Engineer",
    "image_512": "https://..."
  }
}
```

## Search Methods

### Search Messages

```
GET /search.messages
```

**Auth:** requires a **user** token (`xoxp-…`) with `search:read`. Bot tokens
are rejected with `not_allowed_token_type`. The CLI reads this token from
`SLACK_USER_TOKEN`.

**Query params:**
- `query` — the search string (**required**). Supports operators:
  `from:`, `to:`, `with:`, `in:`, `before:`, `after:`, `on:`, `during:`, and a
  `<@U…>` mention token matches messages that @-mention that user.
- `count` — results per page, max 100
- `page` — 1-based page number
- `sort` — `score` (relevance) or `timestamp` (recency)
- `sort_dir` — `asc` or `desc`

**How the CLI builds the query:** the `--mentions/--from/--to/--in` filters are
resolved to IDs and emitted as `<@U…>`, `from:<@U…>`, `to:<@U…>`, `in:<#C…>`;
`--after/--before/--on` become the matching date operators; `--query` is
appended verbatim. All parts are space-joined (logical AND).

**Response (abridged):**
```json
{
  "ok": true,
  "query": "<@U0123456789>",
  "messages": {
    "total": 42,
    "paging": { "count": 20, "total": 42, "page": 1, "pages": 3 },
    "matches": [
      {
        "type": "message",
        "channel": { "id": "C0123456789", "name": "incidents" },
        "user": "U0987654321",
        "username": "jdoe",
        "ts": "1715000000.123456",
        "text": "hey <@U0123456789> can you look at this?",
        "permalink": "https://workspace.slack.com/archives/C0123456789/p1715000000123456"
      }
    ]
  }
}
```

Each match carries a `permalink` and its `channel.name`, so search results are
self-describing — no follow-up call is needed to know where a message lives.
Walk pages with the `page` param up to `messages.paging.pages`.

## Name & Email Resolution

The CLI accepts human-friendly references and resolves them to IDs before
calling the target method, so callers never need a separate lookup step:

- **Channel name → ID** (`--channel "#releases"`): pages `conversations.list`
  (types `public_channel,private_channel`, falling back to `public_channel`
  only if the token lacks `groups:read`) and matches on `name`.
- **User email → ID** (`--user jane@example.com`): one `users.lookupByEmail`
  call.
- **User name → ID** (`--user "Jane Doe"`): pages `users.list` and matches
  (case-insensitive) against each member's `name`, `profile.display_name`, and
  `profile.real_name`. An ambiguous match raises an error listing the
  candidates so the caller can disambiguate with an email or `U…` id.

A value that already looks like an ID (uppercase, prefixed `C/G/D` for channels
or `U/W` for users) is used as-is, skipping the lookup.

## Pagination

Cursor-paginated methods (`conversations.list`, `conversations.history`,
`users.list`) return a `response_metadata.next_cursor`. When it is a non-empty
string, pass it back as the `cursor` argument to fetch the next page; an empty
string means there are no more pages.

## Common Error Slugs

| `error` | Meaning |
|---------|---------|
| `invalid_auth` | Token is invalid |
| `token_revoked` | Token has been revoked |
| `missing_scope` | Token lacks a required OAuth scope (see `needed`) |
| `not_in_channel` | Bot is not a member of the channel |
| `channel_not_found` | Channel ID is wrong or not visible to the bot |
| `user_not_found` | User ID is wrong or not visible |
| `already_reacted` | The reaction already exists on that message |
| `not_allowed_token_type` | `search.messages` was called with a bot token; use `SLACK_USER_TOKEN` |
| `ratelimited` | Too many requests (HTTP 429 with `Retry-After`) |
