#!/usr/bin/env python3
"""
Slack Web API CLI Tool

A command-line interface for interacting with Slack's Web API, mirroring the
tool surface of the @modelcontextprotocol/server-slack MCP server: listing
channels and users, posting messages and thread replies, reading channel and
thread history, adding reactions, and fetching user profiles.

HTTP transport: uses `curl` by default (capturing the status via
`-w "%{http_code}"`) and falls back to Python's stdlib `urllib` when curl is
not on PATH. No third-party libraries are required.

Unlike most REST APIs, Slack returns HTTP 200 even for logical failures and
signals success with an `ok` boolean in the JSON body (with an `error` slug
when `ok` is false). This tool keys error handling off `ok`, not the status.

Environment Variables:
    SLACK_BOT_TOKEN  - Bot user OAuth token (xoxb-...), required.
    SLACK_TEAM_ID    - Workspace/team ID (T...), used to scope channel/user
                       listing. Required by list-channels and list-users.
    SLACK_CHANNEL_IDS - Optional comma-separated channel IDs. When set,
                        list-channels returns exactly these channels (fetched
                        via conversations.info) instead of listing the
                        workspace.
    SLACK_USER_TOKEN - Optional user OAuth token (xoxp-...) with the search:read
                        scope. Required only by `search-messages`: Slack's
                        search API rejects bot tokens (not_allowed_token_type),
                        so cross-workspace search needs a user token.
    SLACK_WRITE_AS   - Optional, `bot` (default) or `user`: who the writes
                        (messages, replies, edits, deletes, DMs, uploads,
                        reactions) are sent as. `user` sends them with
                        SLACK_USER_TOKEN, so they appear under the user's own
                        name (needs chat:write, im:write, files:write,
                        reactions:write on the user token). The global
                        `--as bot|user` flag overrides it for one call.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request


# Slack object IDs are uppercase and follow fixed prefixes; channel/user *names*
# are always lowercase, so these patterns reliably tell an ID from a name.
_CHANNEL_ID_RE = re.compile(r"^[CGD][A-Z0-9]{6,}$")
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{6,}$")


def looks_like_channel_id(value):
    return bool(_CHANNEL_ID_RE.match(value or ""))


def looks_like_user_id(value):
    return bool(_USER_ID_RE.match(value or ""))


# --- Markdown -> Slack mrkdwn ---

# Slack's "mrkdwn" is not CommonMark: links are <url|text> (not [text](url)),
# bold is *single-asterisk* (not **double**), italic is _underscore_ (not
# *asterisk*), and strikethrough is ~single-tilde~ (not ~~double~~). Release
# notes and other docs are authored in standard markdown, so posting them raw
# leaves literal `**`/`[](...)` in the channel. This converts the common subset.
_MD_LINK_RE = re.compile(r"!?\[([^\]]+)\]\((https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"(?<!\*)\*\*(?!\s)(.+?)(?<!\s)\*\*(?!\*)|__(?!\s)(.+?)(?<!\s)__")
_MD_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)")
_MD_STRIKE_RE = re.compile(r"~~(.+?)~~")
_MD_HEADER_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_MD_BULLET_RE = re.compile(r"^(\s*)[*+]\s+")


def markdown_to_mrkdwn(text):
    """Convert common CommonMark markup to Slack mrkdwn.

    Handles links, bold, italic, strikethrough, ATX headers and `*`/`+` bullets.
    Inline code spans and fenced code blocks are protected so their contents are
    never rewritten. Best-effort — not a full markdown parser.
    """
    if not text:
        return text

    # Protect code so markup inside it is left verbatim (```fences``` first, then
    # `inline` spans), swapping each out for a placeholder that survives regex.
    protected = []

    def _stash(match):
        protected.append(match.group(0))
        return "\x00%d\x00" % (len(protected) - 1)

    text = re.sub(r"```.*?```", _stash, text, flags=re.DOTALL)
    text = re.sub(r"`[^`\n]+`", _stash, text)

    lines = []
    for line in text.split("\n"):
        # Headers map to bold; use the bold sentinel so the italic pass below
        # doesn't reinterpret the wrapping asterisks as emphasis.
        line = _MD_HEADER_RE.sub("\x01\\1\x01", line)
        line = _MD_BULLET_RE.sub(r"\1• ", line)
        lines.append(line)
    text = "\n".join(lines)

    text = _MD_LINK_RE.sub(r"<\2|\1>", text)
    # Bold before italic so ** isn't mistaken for two * italic markers. Use a
    # sentinel for the resulting single-asterisk bold, apply italic, then reveal.
    text = _MD_BOLD_RE.sub(lambda m: "\x01%s\x01" % (m.group(1) or m.group(2)), text)
    text = _MD_ITALIC_RE.sub(r"_\1_", text)
    text = _MD_STRIKE_RE.sub(r"~\1~", text)
    text = text.replace("\x01", "*")

    def _unstash(match):
        return protected[int(match.group(1))]

    return re.sub(r"\x00(\d+)\x00", _unstash, text)


# --- HTTP transport (curl by default, urllib fallback) ---

class ApiError(Exception):
    """Raised when the Slack API reports a failure (ok=false) or non-2xx HTTP."""

    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class TransportError(Exception):
    """Raised when the request could not be sent at all (curl/urllib failure)."""


def _curl_cfg_quote(value):
    """Escape a value for use inside a double-quoted curl config entry."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _curl_request(method, url, headers, data):
    """Perform a request with curl, returning (status_code, response_text).

    Headers (including the bearer token), URL and body are passed via a temp
    config file (`-K`) and temp files so nothing sensitive leaks into the
    process argv. The HTTP status is captured with `-w "%{http_code}"`.
    """
    cfg_fd, cfg_path = tempfile.mkstemp(prefix="slack-curl-", suffix=".cfg")
    out_fd, out_path = tempfile.mkstemp(prefix="slack-curl-", suffix=".out")
    os.close(out_fd)
    data_path = None
    try:
        cfg_lines = [
            'request = "{}"'.format(_curl_cfg_quote(method)),
            'url = "{}"'.format(_curl_cfg_quote(url)),
            'output = "{}"'.format(_curl_cfg_quote(out_path)),
            'write-out = "%{http_code}"',
            "silent",
            "show-error",
        ]
        for key, value in headers.items():
            cfg_lines.append('header = "{}: {}"'.format(_curl_cfg_quote(key), _curl_cfg_quote(value)))

        if data is not None:
            data_fd, data_path = tempfile.mkstemp(prefix="slack-curl-", suffix=".dat")
            with os.fdopen(data_fd, "w", encoding="utf-8") as f:
                f.write(data)
            cfg_lines.append('data-binary = "@{}"'.format(_curl_cfg_quote(data_path)))

        with os.fdopen(cfg_fd, "w", encoding="utf-8") as f:
            f.write("\n".join(cfg_lines) + "\n")

        result = subprocess.run(
            ["curl", "-K", cfg_path],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            raise TransportError("curl request failed: {}".format(result.stderr.strip() or "exit code {}".format(result.returncode)))

        status = int(result.stdout.strip() or "0")
        with open(out_path, "r", encoding="utf-8") as f:
            text = f.read()
        return status, text
    finally:
        for path in (cfg_path, out_path, data_path):
            if path and os.path.exists(path):
                os.unlink(path)


def _urllib_request(method, url, headers, data):
    """Perform a request with stdlib urllib, returning (status_code, response_text)."""
    body = data.encode("utf-8") if isinstance(data, str) else data
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.getcode(), resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        # Non-2xx responses surface here; return them like curl would.
        return e.code, e.read().decode("utf-8")
    except urllib.error.URLError as e:
        raise TransportError("urllib request failed: {}".format(e.reason))


def http_request(method, url, headers=None, data=None):
    """Send an HTTP request via curl (default) or urllib (fallback).

    Returns (status_code, response_text). Does not raise on HTTP error status
    codes -- the caller inspects status_code and the Slack `ok` field. Raises
    TransportError when the request cannot be delivered at all.
    """
    headers = dict(headers or {})
    if shutil.which("curl"):
        return _curl_request(method, url, headers, data)
    return _urllib_request(method, url, headers, data)


def _curl_upload(url, file_path):
    """POST a file's raw bytes to a pre-authorized URL with curl.

    Used for the files.getUploadURLExternal upload step, whose URL is already
    authorized so no auth header is needed. The file path is referenced via
    `data-binary = "@..."`, so curl streams the bytes (binary-safe). Returns
    (status_code, response_text); that body is "OK - <size>" on success, not
    JSON.
    """
    out_fd, out_path = tempfile.mkstemp(prefix="slack-curl-", suffix=".out")
    os.close(out_fd)
    cfg_fd, cfg_path = tempfile.mkstemp(prefix="slack-curl-", suffix=".cfg")
    try:
        cfg_lines = [
            'request = "POST"',
            'url = "{}"'.format(_curl_cfg_quote(url)),
            'output = "{}"'.format(_curl_cfg_quote(out_path)),
            'write-out = "%{http_code}"',
            "silent",
            "show-error",
            'data-binary = "@{}"'.format(_curl_cfg_quote(file_path)),
        ]
        with os.fdopen(cfg_fd, "w", encoding="utf-8") as f:
            f.write("\n".join(cfg_lines) + "\n")

        result = subprocess.run(["curl", "-K", cfg_path], capture_output=True, text=True)
        if result.returncode != 0:
            raise TransportError("curl upload failed: {}".format(result.stderr.strip() or "exit code {}".format(result.returncode)))

        status = int(result.stdout.strip() or "0")
        with open(out_path, "r", encoding="utf-8") as f:
            text = f.read()
        return status, text
    finally:
        for path in (cfg_path, out_path):
            if path and os.path.exists(path):
                os.unlink(path)


def _urllib_upload(url, file_path):
    """POST a file's raw bytes to a pre-authorized URL with stdlib urllib."""
    with open(file_path, "rb") as f:
        body = f.read()
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/octet-stream"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.getcode(), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        raise TransportError("urllib upload failed: {}".format(e.reason))


def upload_request(url, file_path):
    """Stream a file's bytes to a pre-authorized upload URL (curl, urllib fallback)."""
    if shutil.which("curl"):
        return _curl_upload(url, file_path)
    return _urllib_upload(url, file_path)


class SlackClient:
    """Client for the Slack Web API (https://slack.com/api)."""

    API_URL = "https://slack.com/api"

    def __init__(self, write_as=None):
        self.token = os.environ.get("SLACK_BOT_TOKEN")
        self.team_id = os.environ.get("SLACK_TEAM_ID")
        self.predefined_channel_ids = os.environ.get("SLACK_CHANNEL_IDS")
        self.user_token = os.environ.get("SLACK_USER_TOKEN")
        self.write_as = (write_as or os.environ.get("SLACK_WRITE_AS") or "bot").strip().lower()

        if not self.token:
            raise EnvironmentError("Missing required environment variable: SLACK_BOT_TOKEN")
        if self.write_as not in ("bot", "user"):
            raise EnvironmentError("SLACK_WRITE_AS / --as must be 'bot' or 'user', not {!r}".format(self.write_as))
        if self.write_as == "user" and not self.user_token:
            raise EnvironmentError("Writing as the user needs SLACK_USER_TOKEN")

    @property
    def write_token(self):
        """Token for writes: the user token when writing as the user, else None (the bot token).

        An explicit token turns off the bot's self-join recovery, which would only
        add the bot to a channel the user is posting in.
        """
        return self.user_token if self.write_as == "user" else None

    def _auth_header_for(self, token=None):
        return {"Authorization": "Bearer {}".format(token or self.token)}

    @property
    def _auth_header(self):
        return self._auth_header_for()

    def _check(self, status, text, method_name):
        """Parse a Slack response, raising ApiError on HTTP or ok=false failure."""
        if not (200 <= status < 300):
            raise ApiError("HTTP {} calling {}: {}".format(status, method_name, text or ""), status)
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError:
            raise ApiError("Non-JSON response from {}: {}".format(method_name, text), status)
        if not payload.get("ok", False):
            error = payload.get("error", "unknown_error")
            detail = payload.get("needed") or payload.get("response_metadata", {}).get("messages")
            msg = "Slack API error on {}: {}".format(method_name, error)
            if detail:
                msg += " ({})".format(detail)
            raise ApiError(msg, status)
        return payload

    @staticmethod
    def _channel_of(params):
        """Pull the channel id out of a params/body dict, if there is one."""
        if not params:
            return None
        return params.get("channel") or params.get("channel_id")

    def _get(self, method_name, params=None, token=None, recover=True):
        """GET a Slack Web API method.

        `token` overrides the bot token. When `recover` is set (and no explicit
        token was given), a not_in_channel/channel_not_found failure triggers
        self-join + retry, then a user-token retry -- see `_recover_channel`.
        """
        params = {k: v for k, v in (params or {}).items() if v is not None}

        def call(tok):
            url = "{}/{}".format(self.API_URL, method_name)
            if params:
                url += "?" + urllib.parse.urlencode(params)
            status, text = http_request("GET", url, headers=self._auth_header_for(tok))
            return self._check(status, text, method_name)

        try:
            return call(token)
        except ApiError as e:
            if not recover or token is not None:
                raise
            return self._recover_channel(
                e, self._channel_of(params),
                retry=lambda: call(None),
                user_retry=(lambda: call(self.user_token)) if self.user_token else None,
            )

    def _post(self, method_name, body, token=None, recover=True):
        """POST JSON to a Slack Web API method.

        `token` overrides the bot token. Writes recover from not_in_channel by
        self-joining the (public) channel and retrying; they do NOT fall back to
        the user token, since acting as the user would be the wrong identity.
        """
        def call(tok):
            headers = dict(self._auth_header_for(tok))
            headers["Content-Type"] = "application/json; charset=utf-8"
            url = "{}/{}".format(self.API_URL, method_name)
            status, text = http_request("POST", url, headers=headers, data=json.dumps(body))
            return self._check(status, text, method_name)

        try:
            return call(token)
        except ApiError as e:
            if not recover or token is not None:
                raise
            return self._recover_channel(
                e, self._channel_of(body),
                retry=lambda: call(None),
                user_retry=None,
            )

    def _recover_channel(self, error, channel_id, retry, user_retry):
        """Recover from not_in_channel by self-joining the channel and retrying.

        A bot can only act in channels it has joined. On not_in_channel (or
        channel_not_found), try to add the bot to the channel
        (conversations.join, public only) and re-run the operation. If the
        channel is private (join unsupported) or the bot lacks channels:join, a
        read can retry with the user token (`user_retry`); a write re-raises
        with guidance to invite the bot.
        """
        msg = str(error)
        if "not_in_channel" not in msg and "channel_not_found" not in msg:
            raise error

        if channel_id:
            try:
                self._post("conversations.join", {"channel": channel_id}, recover=False)
                print("Bot wasn't in {}; joined it and retried.".format(channel_id), file=sys.stderr)
                return retry()
            except ApiError:
                pass  # private channel, or missing channels:join -- fall through

        if user_retry is not None:
            print("Couldn't self-join {}; retrying with the user token."
                  .format(channel_id or "channel"), file=sys.stderr)
            return user_retry()

        raise ApiError(
            "{} -- the bot is not in the channel and could not self-join it "
            "(private channels require a human to /invite the bot).".format(msg),
            getattr(error, "status_code", None),
        )

    # Name/email resolution
    #
    # These let callers pass a human-friendly channel name ("#releases") or a
    # user name/email instead of a raw ID, so the translation happens here in
    # one round of pagination rather than forcing a separate lookup step.

    def _list_channels_page(self, cursor, include_private):
        types = "public_channel,private_channel" if include_private else "public_channel"
        params = {"types": types, "exclude_archived": "true", "limit": 200}
        if self.team_id:
            params["team_id"] = self.team_id
        if cursor:
            params["cursor"] = cursor
        return self._get("conversations.list", params)

    def resolve_channel_id(self, value):
        """Return a channel ID for a value that may be an ID or a channel name.

        Names are matched against conversations.list (public + private when the
        token allows it, falling back to public-only on missing_scope).
        """
        value = (value or "").strip()
        if not value:
            raise ApiError("Empty channel reference")
        if looks_like_channel_id(value):
            return value

        name = value.lstrip("#").strip().lower()
        include_private = True
        cursor = None
        while True:
            try:
                resp = self._list_channels_page(cursor, include_private)
            except ApiError as e:
                # Retry without private channels if the token lacks groups:read.
                if include_private and "missing_scope" in str(e):
                    include_private = False
                    cursor = None
                    continue
                raise
            for channel in resp.get("channels", []):
                if (channel.get("name") or "").lower() == name:
                    return channel.get("id")
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
        raise ApiError("No channel named '#{}' was found. Check the spelling, or that "
                       "the bot can see it (invite it to private channels).".format(name))

    def resolve_user_id(self, value):
        """Return a user ID for a value that may be an ID, an email, or a name.

        Emails use users.lookupByEmail; otherwise the value is matched against
        each member's username, display name, and real name in users.list.
        """
        value = (value or "").strip()
        if not value:
            raise ApiError("Empty user reference")
        if looks_like_user_id(value):
            return value

        if "@" in value and "." in value.split("@")[-1]:
            resp = self._get("users.lookupByEmail", {"email": value})
            return resp.get("user", {}).get("id")

        target = value.lstrip("@").strip().lower()
        matches = []
        cursor = None
        while True:
            params = {"limit": 200}
            if self.team_id:
                params["team_id"] = self.team_id
            if cursor:
                params["cursor"] = cursor
            resp = self._get("users.list", params)
            for member in resp.get("members", []):
                if member.get("deleted"):
                    continue
                profile = member.get("profile", {})
                names = {
                    (member.get("name") or "").lower(),
                    (profile.get("display_name") or "").lower(),
                    (profile.get("display_name_normalized") or "").lower(),
                    (profile.get("real_name") or "").lower(),
                    (profile.get("real_name_normalized") or "").lower(),
                }
                names.discard("")
                if target in names:
                    matches.append(member)
            cursor = resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        if not matches:
            raise ApiError("No user matching '{}' found by username, display name, or real "
                           "name. Try an email address or the U... id.".format(value))
        if len(matches) > 1:
            listed = ", ".join(
                "{} ({})".format(m.get("id"), m.get("profile", {}).get("real_name") or m.get("name"))
                for m in matches[:10]
            )
            raise ApiError("'{}' is ambiguous - multiple users match: {}. Use an email "
                           "address or the U... id.".format(value, listed))
        return matches[0].get("id")

    # Channel Methods

    def list_channels(self, limit=100, cursor=None):
        """List public channels, or the predefined channels when SLACK_CHANNEL_IDS is set.

        Mirrors the MCP server: with SLACK_CHANNEL_IDS, each id is resolved via
        conversations.info; otherwise conversations.list is used.
        """
        if self.predefined_channel_ids:
            ids = [c.strip() for c in self.predefined_channel_ids.split(",") if c.strip()]
            channels = []
            for channel_id in ids:
                resp = self._get("conversations.info", {"channel": channel_id})
                channels.append(resp.get("channel"))
            return {"ok": True, "channels": channels, "response_metadata": {"next_cursor": ""}}

        params = {
            "types": "public_channel",
            "exclude_archived": "true",
            "limit": min(limit, 200),
        }
        if self.team_id:
            params["team_id"] = self.team_id
        if cursor:
            params["cursor"] = cursor
        return self._get("conversations.list", params)

    def get_channel_history(self, channel_id, limit=10):
        """Get recent messages from a channel.

        Recovers automatically when the bot isn't in the channel: _get
        self-joins (public) or falls back to the user token (private). See
        _recover_channel.
        """
        return self._get("conversations.history", {"channel": channel_id, "limit": limit})

    def get_thread_replies(self, channel_id, thread_ts):
        """Get all replies in a message thread (auto-recovers from not_in_channel)."""
        return self._get("conversations.replies", {"channel": channel_id, "ts": thread_ts})

    def join_channel(self, channel_id):
        """Join a public channel so the bot can read/post in it.

        Only works for public channels and needs the channels:join scope; Slack
        does not allow a bot to self-join a private channel (a member must
        invite it). Idempotent: joining a channel the bot is already in is fine.

        @see https://api.slack.com/methods/conversations.join
        """
        return self._post("conversations.join", {"channel": channel_id})

    def open_dm(self, user_id):
        """Open (or fetch the existing) direct-message channel with a user.

        Sending a DM is a two-step affair: you cannot post to a user ID
        directly -- you first open an IM conversation, which returns a `D...`
        channel ID to post into. Idempotent: re-opening returns the same DM.

        @see https://api.slack.com/methods/conversations.open
        """
        resp = self._post("conversations.open", {"users": user_id}, token=self.write_token)
        return resp.get("channel", {}).get("id")

    # Message Methods

    def post_message(self, channel_id, text):
        """Post a new message to a channel."""
        return self._post("chat.postMessage", {"channel": channel_id, "text": text}, token=self.write_token)

    def reply_to_thread(self, channel_id, thread_ts, text):
        """Reply to a specific message thread."""
        return self._post("chat.postMessage", {
            "channel": channel_id,
            "thread_ts": thread_ts,
            "text": text,
        }, token=self.write_token)

    def update_message(self, channel_id, timestamp, text):
        """Edit the text of an existing message (must be one the bot authored).

        @see https://api.slack.com/methods/chat.update
        """
        return self._post("chat.update", {
            "channel": channel_id,
            "ts": timestamp,
            "text": text,
        }, token=self.write_token)

    def delete_message(self, channel_id, timestamp):
        """Delete a message by its timestamp (must be one the bot authored).

        Note: deleting a message that shared an uploaded file removes only the
        post; the file itself lives on until `files.delete`. Conversely,
        `files.delete` leaves a "This file was deleted" tombstone message that
        this method removes.

        @see https://api.slack.com/methods/chat.delete
        """
        return self._post("chat.delete", {
            "channel": channel_id,
            "ts": timestamp,
        }, token=self.write_token)

    def upload_files(self, file_paths, channel_id, comment=None, thread_ts=None):
        """Upload one or more files to a channel, optionally with a message.

        Implements Slack's three-step external upload flow: for each file,
        reserve an upload URL (files.getUploadURLExternal) and stream its bytes
        there, then share them all in one files.completeUploadExternal call.
        `comment` becomes the message text (initial_comment); `thread_ts`
        attaches the share to an existing thread. Returns the
        completeUploadExternal payload.

        @see https://api.slack.com/methods/files.completeUploadExternal
        """
        if not file_paths:
            raise ApiError("No files to upload")

        uploaded = []
        for file_path in file_paths:
            if not os.path.isfile(file_path):
                raise ApiError("File not found: {}".format(file_path))
            filename = os.path.basename(file_path)
            length = os.path.getsize(file_path)

            reserved = self._get("files.getUploadURLExternal", {
                "filename": filename,
                "length": length,
            }, token=self.write_token)
            upload_url = reserved.get("upload_url")
            file_id = reserved.get("file_id")
            if not upload_url or not file_id:
                raise ApiError("files.getUploadURLExternal returned no upload_url/file_id for {}".format(filename))

            status, text = upload_request(upload_url, file_path)
            if not (200 <= status < 300):
                raise ApiError("Uploading {} failed (HTTP {}): {}".format(filename, status, text))

            uploaded.append({"id": file_id, "title": filename})

        body = {"files": uploaded, "channel_id": channel_id}
        if comment is not None:
            body["initial_comment"] = comment
        if thread_ts:
            body["thread_ts"] = thread_ts
        return self._post("files.completeUploadExternal", body, token=self.write_token)

    def add_reaction(self, channel_id, timestamp, reaction):
        """Add a reaction emoji to a message (emoji name without colons)."""
        return self._post("reactions.add", {
            "channel": channel_id,
            "timestamp": timestamp,
            "name": reaction,
        }, token=self.write_token)

    # User Methods

    def list_users(self, limit=100, cursor=None):
        """List workspace users with basic profile information."""
        params = {"limit": min(limit, 200)}
        if self.team_id:
            params["team_id"] = self.team_id
        if cursor:
            params["cursor"] = cursor
        return self._get("users.list", params)

    def get_user_profile(self, user_id):
        """Get detailed profile information for a specific user."""
        return self._get("users.profile.get", {"user": user_id, "include_labels": "true"})

    # Search

    def search_messages(self, query, count=20, page=1, sort="timestamp", sort_dir="desc"):
        """Search messages across the whole workspace in a single call.

        This is the right tool for "find every message that mentions / is from /
        is in ..." questions: one call, indexed across all channels the token's
        user can see, with a permalink per match -- far better than paging
        conversations.history channel by channel.

        Requires a user token (search.messages rejects bot tokens with
        not_allowed_token_type), so it uses SLACK_USER_TOKEN.

        @see https://api.slack.com/methods/search.messages
        """
        if not self.user_token:
            raise EnvironmentError(
                "search-messages needs a Slack user token with the search:read scope. "
                "Set SLACK_USER_TOKEN (xoxp-...): bot tokens cannot call search.messages."
            )
        params = {
            "query": query,
            "count": min(count, 100),
            "page": page,
            "sort": sort,          # "timestamp" (newest first) or "score" (relevance)
            "sort_dir": sort_dir,  # "desc" or "asc"
        }
        return self._get("search.messages", params, token=self.user_token)


def output_json(data):
    """Output data as formatted JSON."""
    print(json.dumps(data, indent=2, default=str))


def main():
    parser = argparse.ArgumentParser(
        description="Slack Web API CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--as", dest="write_as", choices=["bot", "user"], default=None,
                        help="Send writes as the bot or as the user (default: $SLACK_WRITE_AS, else bot)")
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # list-channels
    p_channels = subparsers.add_parser("list-channels", help="List public (or predefined) channels")
    p_channels.add_argument("--limit", "-l", type=int, default=100,
                            help="Max channels to return, capped at 200 (default: 100)")
    p_channels.add_argument("--cursor", "-c", default=None, help="Pagination cursor")

    # get-history
    p_history = subparsers.add_parser("get-history", help="Get recent messages from a channel")
    p_history.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                           help="Channel name (#releases) or ID (C0123456789)")
    p_history.add_argument("--limit", "-l", type=int, default=10,
                           help="Number of messages to retrieve (default: 10)")

    # get-thread-replies
    p_thread = subparsers.add_parser("get-thread-replies", help="Get all replies in a thread")
    p_thread.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                          help="Channel name (#releases) or ID (C0123456789)")
    p_thread.add_argument("--thread-ts", "-T", required=True,
                          help="Parent message timestamp (e.g. 1234567890.123456)")

    # post-message
    p_post = subparsers.add_parser("post-message", help="Post a message to a channel or a user DM")
    p_post_target = p_post.add_mutually_exclusive_group(required=True)
    p_post_target.add_argument("--channel", "--channel-id", "-C", dest="channel",
                          help="Channel name (#releases) or ID (C0123456789)")
    p_post_target.add_argument("--user", "-u", dest="user",
                          help="DM a user by ID (U…), email, or name/display name")
    p_post.add_argument("--text", "-t", default=None, help="Message text")
    p_post.add_argument("--text-file", "-F", default=None,
                        help="Read message text from a file ('-' for stdin)")
    p_post.add_argument("--file", "-f", dest="files", action="append", default=None,
                        help="Path to a file to attach (repeat for multiple). The "
                             "message text becomes the file's comment.")
    p_post.add_argument("--no-markdown", dest="no_markdown", action="store_true",
                        help="Post --text-file content verbatim instead of "
                             "converting markdown to Slack mrkdwn.")

    # reply-thread
    p_reply = subparsers.add_parser("reply-thread", help="Reply to a message thread")
    p_reply_target = p_reply.add_mutually_exclusive_group(required=True)
    p_reply_target.add_argument("--channel", "--channel-id", "-C", dest="channel",
                          help="Channel name (#releases) or ID (C0123456789)")
    p_reply_target.add_argument("--user", "-u", dest="user",
                          help="DM a user by ID (U…), email, or name/display name")
    p_reply.add_argument("--thread-ts", "-T", required=True, help="Parent message timestamp")
    p_reply.add_argument("--text", "-t", default=None, help="Reply text")
    p_reply.add_argument("--text-file", "-F", default=None,
                         help="Read reply text from a file ('-' for stdin)")
    p_reply.add_argument("--file", "-f", dest="files", action="append", default=None,
                         help="Path to a file to attach (repeat for multiple). The "
                              "reply text becomes the file's comment.")
    p_reply.add_argument("--no-markdown", dest="no_markdown", action="store_true",
                         help="Post --text-file content verbatim instead of "
                              "converting markdown to Slack mrkdwn.")

    # edit-message
    p_edit = subparsers.add_parser("edit-message", help="Edit an existing message's text")
    p_edit.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                        help="Channel name (#releases) or ID (C0123456789)")
    p_edit.add_argument("--timestamp", "--ts", "-s", dest="timestamp", required=True,
                        help="Timestamp (ts) of the message to edit")
    p_edit.add_argument("--text", "-t", default=None, help="New message text")
    p_edit.add_argument("--text-file", "-F", default=None,
                        help="Read new message text from a file ('-' for stdin)")
    p_edit.add_argument("--no-markdown", dest="no_markdown", action="store_true",
                        help="Use --text-file content verbatim instead of "
                             "converting markdown to Slack mrkdwn.")

    # delete-message
    p_delete = subparsers.add_parser("delete-message", help="Delete a message by timestamp")
    p_delete.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                          help="Channel name (#releases) or ID (C0123456789)")
    p_delete.add_argument("--timestamp", "--ts", "-s", dest="timestamp", required=True,
                          help="Timestamp (ts) of the message to delete")

    # add-reaction
    p_react = subparsers.add_parser("add-reaction", help="Add a reaction emoji to a message")
    p_react.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                          help="Channel name (#releases) or ID (C0123456789)")
    p_react.add_argument("--timestamp", "-s", required=True, help="Target message timestamp")
    p_react.add_argument("--reaction", "-e", required=True,
                         help="Emoji name without colons (e.g. thumbsup)")

    # join-channel
    p_join = subparsers.add_parser("join-channel",
                                   help="Join a public channel (bot self-join; public only)")
    p_join.add_argument("--channel", "--channel-id", "-C", dest="channel", required=True,
                        help="Channel name (#releases) or ID (C0123456789)")

    # list-users
    p_users = subparsers.add_parser("list-users", help="List workspace users")
    p_users.add_argument("--limit", "-l", type=int, default=100,
                         help="Max users to return, capped at 200 (default: 100)")
    p_users.add_argument("--cursor", "-c", default=None, help="Pagination cursor")

    # get-user-profile
    p_profile = subparsers.add_parser("get-user-profile", help="Get a user's detailed profile")
    p_profile.add_argument("--user", "--user-id", "-u", dest="user", required=True,
                           help="User ID (U0123456789), email, or name/display name")

    # search-messages
    p_search = subparsers.add_parser(
        "search-messages",
        help="Search messages across the workspace (needs SLACK_USER_TOKEN)",
        description="Search messages across all visible channels in one call. Combine free "
                    "text with the convenience filters below; they are AND-ed into a single "
                    "Slack search query. Requires a user token with search:read.",
    )
    p_search.add_argument("--query", "-q", default=None,
                          help="Free-text query, may include raw Slack search operators")
    p_search.add_argument("--mentions", "-m", default=None,
                          help="Find messages that @-mention this user (ID, email, or name)")
    p_search.add_argument("--from", dest="from_user", default=None,
                          help="Find messages sent BY this user (ID, email, or name)")
    p_search.add_argument("--to", dest="to_user", default=None,
                          help="Find messages/DMs sent TO this user (ID, email, or name)")
    p_search.add_argument("--in", dest="in_channel", default=None,
                          help="Restrict to a channel (name #releases or ID)")
    p_search.add_argument("--after", default=None, help="Only messages after this date (YYYY-MM-DD)")
    p_search.add_argument("--before", default=None, help="Only messages before this date (YYYY-MM-DD)")
    p_search.add_argument("--on", default=None, help="Only messages on this date (YYYY-MM-DD)")
    p_search.add_argument("--count", "-l", type=int, default=20,
                          help="Results per page, capped at 100 (default: 20)")
    p_search.add_argument("--page", "-p", type=int, default=1, help="Page number (default: 1)")
    p_search.add_argument("--sort", default="timestamp", choices=["timestamp", "score"],
                          help="Sort by recency (timestamp) or relevance (score); default timestamp")
    p_search.add_argument("--sort-dir", default="desc", choices=["desc", "asc"],
                          help="Sort direction (default: desc = newest first)")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    def resolve_text(direct, from_file, no_markdown=False):
        """Resolve message text from --text or --text-file ('-' = stdin).

        Text read from a file is treated as markdown and converted to Slack
        mrkdwn (unless --no-markdown is given), since docs/release notes are
        authored in standard markdown. Inline --text is passed through verbatim.
        """
        if from_file:
            if from_file == "-":
                text = sys.stdin.read()
            else:
                with open(from_file, "r", encoding="utf-8") as f:
                    text = f.read()
            return text if no_markdown else markdown_to_mrkdwn(text)
        return direct

    def resolve_channel(client, value):
        """Resolve a channel name/ID to an ID, noting the translation on stderr."""
        channel_id = client.resolve_channel_id(value)
        if channel_id != value:
            print(f"Resolved channel '{value}' -> {channel_id}", file=sys.stderr)
        return channel_id

    def resolve_user(client, value):
        """Resolve a user name/email/ID to an ID, noting the translation on stderr."""
        user_id = client.resolve_user_id(value)
        if user_id != value:
            print(f"Resolved user '{value}' -> {user_id}", file=sys.stderr)
        return user_id

    def looks_like_email(value):
        value = (value or "").strip()
        return "@" in value and "." in value.split("@")[-1]

    def open_user_dm(client, value):
        """Resolve a user reference to its DM channel ID (opening the IM)."""
        user_id = resolve_user(client, value)
        dm_id = client.open_dm(user_id)
        if not dm_id:
            raise ApiError("Could not open a DM channel with user {}".format(user_id))
        print(f"Opened DM with {user_id} -> {dm_id}", file=sys.stderr)
        return dm_id

    def resolve_destination(client, channel, user):
        """Resolve a post target to a channel ID.

        An explicit --user always DMs. A --channel that actually names a user
        (a U… ID or an email) is treated as a DM too, so the natural mistake of
        passing a person to --channel still does the right thing instead of
        failing with "no channel named …".
        """
        if user:
            return open_user_dm(client, user)
        if looks_like_user_id(channel) or looks_like_email(channel):
            print(f"'{channel}' looks like a user, not a channel; sending a DM.", file=sys.stderr)
            return open_user_dm(client, channel)
        return resolve_channel(client, channel)

    try:
        client = SlackClient(write_as=args.write_as)

        if args.command == "list-channels":
            result = client.list_channels(args.limit, args.cursor)
            output_json(result)

        elif args.command == "get-history":
            channel_id = resolve_channel(client, args.channel)
            result = client.get_channel_history(channel_id, args.limit)
            output_json(result)

        elif args.command == "get-thread-replies":
            channel_id = resolve_channel(client, args.channel)
            result = client.get_thread_replies(channel_id, args.thread_ts)
            output_json(result)

        elif args.command == "post-message":
            text = resolve_text(args.text, args.text_file, args.no_markdown)
            channel_id = resolve_destination(client, args.channel, args.user)
            if args.files:
                # With attachments, the text rides along as the file comment.
                result = client.upload_files(args.files, channel_id, comment=text)
            else:
                if text is None:
                    print("Error: provide --text, --text-file, or --file.", file=sys.stderr)
                    sys.exit(1)
                result = client.post_message(channel_id, text)
            output_json(result)

        elif args.command == "reply-thread":
            text = resolve_text(args.text, args.text_file, args.no_markdown)
            channel_id = resolve_destination(client, args.channel, args.user)
            if args.files:
                result = client.upload_files(args.files, channel_id, comment=text,
                                             thread_ts=args.thread_ts)
            else:
                if text is None:
                    print("Error: provide --text, --text-file, or --file.", file=sys.stderr)
                    sys.exit(1)
                result = client.reply_to_thread(channel_id, args.thread_ts, text)
            output_json(result)

        elif args.command == "edit-message":
            text = resolve_text(args.text, args.text_file, args.no_markdown)
            if text is None:
                print("Error: provide --text or --text-file.", file=sys.stderr)
                sys.exit(1)
            channel_id = resolve_channel(client, args.channel)
            result = client.update_message(channel_id, args.timestamp, text)
            output_json(result)

        elif args.command == "delete-message":
            channel_id = resolve_channel(client, args.channel)
            result = client.delete_message(channel_id, args.timestamp)
            output_json(result)

        elif args.command == "add-reaction":
            channel_id = resolve_channel(client, args.channel)
            result = client.add_reaction(channel_id, args.timestamp, args.reaction)
            output_json(result)

        elif args.command == "join-channel":
            channel_id = resolve_channel(client, args.channel)
            result = client.join_channel(channel_id)
            output_json(result)

        elif args.command == "list-users":
            result = client.list_users(args.limit, args.cursor)
            output_json(result)

        elif args.command == "get-user-profile":
            user_id = resolve_user(client, args.user)
            result = client.get_user_profile(user_id)
            output_json(result)

        elif args.command == "search-messages":
            # Build one Slack search query from the free text plus the
            # convenience filters. User/channel references are resolved to IDs
            # and emitted as the encoded forms Slack search understands
            # (<@U…> for a person, <#C…> for a channel).
            parts = []
            if args.query:
                parts.append(args.query)
            if args.mentions:
                parts.append("<@{}>".format(resolve_user(client, args.mentions)))
            if args.from_user:
                parts.append("from:<@{}>".format(resolve_user(client, args.from_user)))
            if args.to_user:
                parts.append("to:<@{}>".format(resolve_user(client, args.to_user)))
            if args.in_channel:
                parts.append("in:<#{}>".format(resolve_channel(client, args.in_channel)))
            if args.after:
                parts.append("after:{}".format(args.after))
            if args.before:
                parts.append("before:{}".format(args.before))
            if args.on:
                parts.append("on:{}".format(args.on))
            query = " ".join(parts).strip()
            if not query:
                print("Error: provide --query and/or --mentions/--from/--to/--in/--after/...",
                      file=sys.stderr)
                sys.exit(1)
            print(f"Search query: {query}", file=sys.stderr)
            result = client.search_messages(query, args.count, args.page, args.sort, args.sort_dir)
            output_json(result)

    except EnvironmentError as e:
        print(f"Configuration Error: {e}", file=sys.stderr)
        sys.exit(1)
    except ApiError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except TransportError as e:
        print(f"Network Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
