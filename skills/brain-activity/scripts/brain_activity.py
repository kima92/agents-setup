#!/usr/bin/env python3
"""Chika Brain conversation CLI for Chikabase.

Drives Brain "activities" (AI conversations) through the Chikabase REST API:
start a new session and watch the agent work, send a follow-up to an existing
one, and pull back conversations, messages, and artifacts by id. Designed to
run inside a Chika Brain agent session, where the CHIKABASE_* environment
variables are injected automatically, but works anywhere those variables (or
an email/password pair) are set.

Conventions (shared with the sibling arial-test-executor/testrail/zendesk
skills): env-var auth, curl-with-urllib fallback transport, JSON on stdout,
human-readable progress and errors on stderr.
"""

import argparse
import json
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

# Non-ASCII output (Hebrew, Arabic, emoji, ...) must survive the trip to the
# terminal or a pipe even when the ambient locale is C/POSIX, where stdout
# would otherwise default to ASCII and raise UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):  # pragma: no cover - pre-3.7 / odd stream
        pass

ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# An assistant reply is "done" once it leaves the streaming state. `error` and
# `aborted` are terminal too — the agent stopped, just not happily — so the
# monitor returns them instead of hanging until the timeout.
TERMINAL_MESSAGE_STATUSES = {"completed", "error", "aborted"}
# Preset generation runs as a background agent; its result endpoint reports
# running until the agent has written the preset (or given up).
TERMINAL_GENERATION_STATUSES = {"completed", "failed"}
DEFAULT_GENERATION_TIMEOUT_SECONDS = 600
# How much of a conversation `generate-preset --from-activity` hands the
# generator: enough to see the process, short enough to stay a prompt.
TRANSCRIPT_CHAR_BUDGET = 12000
TRANSCRIPT_ASSISTANT_CHAR_LIMIT = 1500
PRESET_FIELDS = (
    "name", "slug", "description", "icon", "systemPrompt", "allowedTools",
    "pluginRefs", "requiredCommands",
)
DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_WAIT_TIMEOUT_SECONDS = 900
HTTP_TIMEOUT_SECONDS = 120
# Limits of POST /brain/activities/:id/artifacts/upload (brain-artifact.controller.ts).
MAX_UPLOAD_FILES = 20
MAX_UPLOAD_FILE_SIZE = 25 * 1024 * 1024
_CACHED_TOKEN = None


class ConfigurationError(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, message, url):
        super().__init__(f"Chikabase API error {status} on {url}: {message}")
        self.status = status


def fail(message):
    print(message, file=sys.stderr)
    sys.exit(1)


def emit(data):
    print(json.dumps(data, indent=2, default=str, ensure_ascii=False))


def log(message):
    print(message, file=sys.stderr)


def get_server_root():
    """The configured server root — every route is concatenated onto this.

    Relative to the Nest root the controllers are literally `/api/brain/...`
    (there is no global prefix) and `/auth/...`. Configure CHIKABASE_BASE_URL to
    whatever prefix reaches that root: `https://chikabase.payme.io/api` for the
    hosted proxy, `http://localhost:3000` for a direct local backend.
    """
    base = os.environ.get("CHIKABASE_BASE_URL", "http://localhost:3000")
    return base.rstrip("/")


def get_base_url():
    """Base for the `/api/...` controllers (brain routes hang off this)."""
    return get_server_root() + "/api"


def get_root_url():
    """Server root — auth routes live directly here, not under `/api`."""
    return get_server_root()


def get_token():
    """Bearer token: the injected access key first, else an email/password login.

    Inside a Brain session CHIKABASE_USER_ACCESS_KEY is present and this never
    hits the network. Standalone, it falls back to the Postman login flow using
    CHIKABASE_EMAIL/CHIKABASE_PASSWORD and caches the minted token for the run.
    """
    global _CACHED_TOKEN
    token = os.environ.get("CHIKABASE_USER_ACCESS_KEY")
    if token:
        return token
    if _CACHED_TOKEN:
        return _CACHED_TOKEN
    _CACHED_TOKEN = login_with_password()
    return _CACHED_TOKEN


def login_with_password():
    email = os.environ.get("CHIKABASE_USER_EMAIL") or os.environ.get(
        "CHIKABASE_EMAIL"
    )
    password = os.environ.get("CHIKABASE_USER_PASS") or os.environ.get(
        "CHIKABASE_PASSWORD"
    )
    if not email or not password:
        raise ConfigurationError(
            "Configuration Error: no credentials. Inside a Chika Brain session "
            "CHIKABASE_USER_ACCESS_KEY is injected automatically; otherwise "
            "export it, or set CHIKABASE_USER_EMAIL and CHIKABASE_USER_PASS so "
            "the CLI can log in for you."
        )
    url = get_root_url() + "/auth/login"
    response = _send_request(
        "POST", url, token=None, body={"email": email, "password": password}
    )
    token = response.get("access_token") if isinstance(response, dict) else None
    if not token:
        raise ConfigurationError(
            "Login succeeded but no access_token was returned by /auth/login."
        )
    user = response.get("user") or {}
    if user.get("defaultWorkspaceId") and not os.environ.get(
        "CHIKABASE_WORKSPACE_ID"
    ):
        os.environ["CHIKABASE_WORKSPACE_ID"] = str(user["defaultWorkspaceId"])
    log("Logged in as %s via email/password." % email)
    return token


def http_request(method, url, body=None):
    return _send_request(method, url, get_token(), body)


def _send_request(method, url, token, body):
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    if shutil.which("curl"):
        return _curl_request(method, url, token, payload)
    return _urllib_request(method, url, token, payload)


def _curl_request(method, url, token, payload):
    # The Authorization header goes through a temp curl config file so the
    # token never appears in argv (visible via `ps`).
    config_file = tempfile.NamedTemporaryFile("w", suffix=".curlcfg", delete=False)
    try:
        if token:
            config_file.write('header = "Authorization: Bearer %s"\n' % token)
        config_file.close()
        command = [
            "curl", "-sS", "-X", method, "-K", config_file.name,
            "-H", "Content-Type: application/json",
            "-w", "\n%{http_code}",
            "--max-time", str(HTTP_TIMEOUT_SECONDS),
            url,
        ]
        if payload is not None:
            command += ["--data-binary", "@-"]
        completed = subprocess.run(
            command, input=payload, capture_output=True,
            timeout=HTTP_TIMEOUT_SECONDS + 10,
        )
        if completed.returncode != 0:
            raise ApiError(
                0, completed.stderr.decode("utf-8", "replace").strip(), url
            )
        raw = completed.stdout.decode("utf-8", "replace")
        body_text, _, status_text = raw.rpartition("\n")
        return _parse_response(int(status_text or 0), body_text, url)
    finally:
        os.unlink(config_file.name)


def _urllib_request(method, url, token, payload):
    request = urllib.request.Request(url, data=payload, method=method)
    if token:
        request.add_header("Authorization", "Bearer %s" % token)
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return _parse_response(
                response.status, response.read().decode("utf-8", "replace"), url
            )
    except urllib.error.HTTPError as err:
        return _parse_response(err.code, err.read().decode("utf-8", "replace"), url)
    except urllib.error.URLError as err:
        raise ApiError(0, str(err.reason), url)


def _parse_response(status, body_text, url):
    body_text = body_text.strip()
    parsed = None
    if body_text:
        try:
            parsed = json.loads(body_text)
        except ValueError:
            parsed = body_text
    if status >= 400 or status == 0:
        message = parsed.get("message") if isinstance(parsed, dict) else parsed
        if isinstance(message, list):
            message = "; ".join(str(item) for item in message)
        raise ApiError(status, message or "request failed", url)
    return parsed


def api_get(path):
    return http_request("GET", get_base_url() + path)


def api_post(path, body=None):
    return http_request("POST", get_base_url() + path, body)


def api_put(path, body=None):
    return http_request("PUT", get_base_url() + path, body)


def validate_upload_paths(paths):
    """Fail fast, before any request, on files the upload route would refuse."""
    if len(paths) > MAX_UPLOAD_FILES:
        raise ConfigurationError(
            "At most %d files per upload (got %d)" % (MAX_UPLOAD_FILES, len(paths))
        )
    for path in paths:
        if not os.path.isfile(path):
            raise ConfigurationError("Not a file: %s" % path)
        if os.path.getsize(path) > MAX_UPLOAD_FILE_SIZE:
            raise ConfigurationError(
                "%s is larger than the %d MB upload limit"
                % (path, MAX_UPLOAD_FILE_SIZE // (1024 * 1024))
            )


def upload_files(url, paths):
    """POST files as multipart/form-data (field `files`); returns the parsed body."""
    token = get_token()
    if shutil.which("curl"):
        return _curl_upload(url, token, paths)
    return _urllib_upload(url, token, paths)


def _curl_upload(url, token, paths):
    config_file = tempfile.NamedTemporaryFile("w", suffix=".curlcfg", delete=False)
    try:
        config_file.write('header = "Authorization: Bearer %s"\n' % token)
        config_file.close()
        command = [
            "curl", "-sS", "-X", "POST", "-K", config_file.name,
            "-w", "\n%{http_code}",
            "--max-time", str(HTTP_TIMEOUT_SECONDS),
        ]
        for path in paths:
            # Quote the path so `;` or `,` in a file name is not read as a
            # curl -F option separator.
            quoted = path.replace("\\", "\\\\").replace('"', '\\"')
            command += ["-F", 'files=@"%s"' % quoted]
        command.append(url)
        completed = subprocess.run(
            command, capture_output=True, timeout=HTTP_TIMEOUT_SECONDS + 10,
        )
        if completed.returncode != 0:
            raise ApiError(
                0, completed.stderr.decode("utf-8", "replace").strip(), url
            )
        raw = completed.stdout.decode("utf-8", "replace")
        body_text, _, status_text = raw.rpartition("\n")
        return _parse_response(int(status_text or 0), body_text, url)
    finally:
        os.unlink(config_file.name)


def _urllib_upload(url, token, paths):
    boundary = "----brain-activity-%d" % int(time.time() * 1000)
    parts = []
    for path in paths:
        name = os.path.basename(path).replace('"', "%22")
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        with open(path, "rb") as handle:
            content = handle.read()
        parts.append(
            (
                "--%s\r\nContent-Disposition: form-data; name=\"files\"; "
                "filename=\"%s\"\r\nContent-Type: %s\r\n\r\n" % (boundary, name, mime)
            ).encode("utf-8") + content + b"\r\n"
        )
    payload = b"".join(parts) + ("--%s--\r\n" % boundary).encode("utf-8")
    request = urllib.request.Request(url, data=payload, method="POST")
    request.add_header("Authorization", "Bearer %s" % token)
    request.add_header("Content-Type", "multipart/form-data; boundary=%s" % boundary)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return _parse_response(
                response.status, response.read().decode("utf-8", "replace"), url
            )
    except urllib.error.HTTPError as err:
        return _parse_response(err.code, err.read().decode("utf-8", "replace"), url)
    except urllib.error.URLError as err:
        raise ApiError(0, str(err.reason), url)


def upload_artifacts(activity_id, paths, message_id=None):
    """Upload files as artifacts of an activity.

    The server stores each file under `.artifacts/<name>` and pins it to the
    activity, unpinning an earlier upload with the same name, so a re-upload
    replaces the previous version. `message_id` pins on that branch of the
    conversation instead of the newest one.
    """
    validate_upload_paths(paths)
    path = "/brain/activities/%d/artifacts/upload" % activity_id
    if message_id is not None:
        path += "?messageId=%d" % message_id
    uploaded = upload_files(get_base_url() + path, paths)
    return [summarize_artifact(artifact) for artifact in uploaded or []]


def resolve_workspace_id(explicit):
    if explicit is not None:
        return explicit
    from_env = os.environ.get("CHIKABASE_WORKSPACE_ID")
    if from_env:
        return int(from_env)
    raise ConfigurationError(
        "Configuration Error: no workspace id. Pass --workspace-id or set "
        "CHIKABASE_WORKSPACE_ID (injected automatically in Brain sessions; the "
        "email/password login also fills it from your default workspace)."
    )


def describe_user(user):
    return "%s <%s> (id %s)" % (
        user.get("fullName") or "?", user.get("email"), user.get("id")
    )


def fetch_org_users():
    """The org roster, resolvable by any authenticated user (no admin needed).

    `/tasks/assignable-users` is the authoritative org set ({id, email}); the
    leaderboard adds display names but isn't strictly org-scoped, so its
    fullName is grafted on only for ids already in the roster — a name lookup
    can never match someone outside the org. Mirrors how the Brain UI knows
    other users without the admin-only /users route.
    """
    roster = api_get("/tasks/assignable-users")
    users = {
        int(user["id"]): {
            "id": int(user["id"]), "email": user.get("email"), "fullName": None
        }
        for user in roster
        if user.get("id") is not None
    }
    try:
        for row in api_get("/metrics/leaderboard?limit=1000"):
            user_id = row.get("userId")
            if user_id in users and row.get("fullName"):
                users[user_id]["fullName"] = row["fullName"]
    except ApiError:
        pass
    return list(users.values())


def resolve_user_id(value):
    """A user reference is a numeric id, or an email/name substring to look up.

    Substrings are matched case-insensitively against org emails first, then
    full names. Exactly one match resolves; zero or many is a hard error so a
    filter never silently targets the wrong person. Pass a numeric id to skip
    the lookup entirely.
    """
    if value is None:
        return None
    if value.isdigit():
        return int(value)
    needle = value.strip().lower()
    users = fetch_org_users()
    matches = [u for u in users if needle in (u.get("email") or "").lower()]
    if not matches:
        matches = [u for u in users if needle in (u.get("fullName") or "").lower()]
    if not matches:
        fail("No org user matches %r (searched email and full name)." % value)
    if len(matches) > 1:
        listed = "; ".join(describe_user(u) for u in matches[:10])
        fail(
            "Ambiguous user %r — %d matches: %s. Narrow it or pass the numeric "
            "id." % (value, len(matches), listed)
        )
    log("Resolved user %r → %s" % (value, describe_user(matches[0])))
    return int(matches[0]["id"])


def parse_id_list(raw, flag):
    try:
        return [int(part) for part in raw.split(",") if part.strip()]
    except ValueError:
        fail("Invalid %s %r: expected comma-separated integers." % (flag, raw))


def parse_csv(raw):
    return [part.strip() for part in raw.split(",") if part.strip()]


def truncate(text, limit):
    if text is None:
        return ""
    return text if len(text) <= limit else text[:limit] + "…"


def summarize_activity(activity):
    return {
        "id": activity.get("id"),
        "title": activity.get("title"),
        "type": activity.get("type"),
        "status": activity.get("status"),
        "workspaceId": activity.get("workspaceId"),
        "createdBy": activity.get("createdBy"),
        "systemPrompt": activity.get("systemPrompt"),
        "createdAt": activity.get("createdAt"),
        "updatedAt": activity.get("updatedAt"),
    }


def summarize_message(message, content_limit):
    return {
        "id": message.get("id"),
        "role": message.get("role"),
        "status": message.get("status"),
        "parentMessageId": message.get("parentMessageId"),
        "presetSlug": message.get("presetSlug"),
        "content": truncate(message.get("content"), content_limit),
        "artifactIds": message.get("artifactIds") or [],
        "resourceCount": len(message.get("resources") or []),
        "createdAt": message.get("createdAt"),
    }


def summarize_artifact(artifact):
    summary = {
        "id": artifact.get("id"),
        "title": artifact.get("title"),
        "type": artifact.get("type"),
        "createdAt": artifact.get("createdAt"),
    }
    if artifact.get("filePath"):
        summary["filePath"] = artifact["filePath"]
    if artifact.get("brainActivityId"):
        summary["activityId"] = int(artifact["brainActivityId"])
    return summary


def create_activity(workspace_id, title, description, preset_slug):
    body = {"workspaceId": workspace_id}
    if title:
        body["title"] = title
    if description:
        body["description"] = description
    if preset_slug:
        body["systemPrompt"] = {"preset": preset_slug}
    return api_post("/brain/activities", body)


def send_message(activity_id, message, preset_slug, artifact_ids, allowed_tools,
                 system_prompt):
    body = {"message": message}
    if preset_slug:
        body["presetSlug"] = preset_slug
    if artifact_ids:
        body["artifactIds"] = artifact_ids
    if allowed_tools:
        body["allowedTools"] = allowed_tools
    if system_prompt:
        body["systemPromptOverride"] = system_prompt
    return api_post("/brain/activities/%d/messages" % activity_id, body)


AUTO_PRESET_CONTEXT_TURNS = 4


def build_recent_turns(activity_id):
    """Last few user/assistant turns plus the preset of the latest user turn."""
    messages = api_get("/brain/activities/%d/messages" % activity_id)
    turns = [
        m for m in messages
        if m.get("role") in ("user", "assistant")
        and (m.get("content") or "").strip()
        and m.get("status") != "streaming"
    ]
    turns.sort(key=lambda m: (m.get("createdAt") or "", m.get("id") or 0))
    current_preset = next(
        (m.get("presetSlug") for m in reversed(turns)
         if m.get("role") == "user" and m.get("presetSlug")),
        None,
    )
    recent = [
        {"role": m["role"], "content": m["content"]}
        for m in turns[-AUTO_PRESET_CONTEXT_TURNS:]
    ]
    return recent, current_preset


def route_preset(message, activity_id=None, current_preset=None):
    """Ask Chikabase's Auto mode which preset should handle `message`."""
    body = {"message": message}
    if activity_id is not None:
        recent, last_preset = build_recent_turns(activity_id)
        if recent:
            body["recentTurns"] = recent
        current_preset = current_preset or last_preset
    if current_preset:
        body["currentPresetSlug"] = current_preset
    return api_post("/brain/presets/route", body)


def find_assistant_reply(activity_id, user_message_id):
    """The assistant reply is the newest message whose parent is our user turn.

    Reruns/forks add siblings under the same user message, so pick the highest
    id — that is the reply the send we just made is producing.
    """
    messages = api_get("/brain/activities/%d/messages" % activity_id)
    replies = [
        message
        for message in messages
        if message.get("role") == "assistant"
        and message.get("parentMessageId") == user_message_id
    ]
    if not replies:
        return None
    return max(replies, key=lambda message: message.get("id") or 0)


def monitor_assistant(activity_id, user_message_id, timeout_seconds,
                      poll_interval_seconds):
    """Poll until the assistant reply for our user turn leaves 'streaming'.

    Progress (status transitions and resource counts as the agent reads files,
    runs searches, calls APIs) is logged to stderr so a watching human sees the
    agent working; the resolved message is returned for the JSON payload.
    """
    deadline = time.monotonic() + timeout_seconds
    last_signature = None
    while True:
        reply = find_assistant_reply(activity_id, user_message_id)
        if reply is not None:
            status = reply.get("status")
            resource_count = len(reply.get("resources") or [])
            signature = (status, resource_count)
            if signature != last_signature:
                log(
                    "assistant message %s: status=%s resources=%d"
                    % (reply.get("id"), status, resource_count)
                )
                last_signature = signature
            if status in TERMINAL_MESSAGE_STATUSES:
                return reply
        elif last_signature is None:
            log("waiting for the agent to start…")
            last_signature = ("pending", 0)
        if time.monotonic() >= deadline:
            fail(
                "Timed out after %ds waiting for the assistant reply in activity "
                "%d. It may still be running — check with: messages "
                "--activity-id %d" % (timeout_seconds, activity_id, activity_id)
            )
        time.sleep(poll_interval_seconds)


def resolve_generated_artifacts(reply):
    artifacts = []
    for artifact_id in reply.get("artifactIds") or []:
        try:
            meta = api_get("/brain/artifacts/%d/meta" % int(artifact_id))
            artifacts.append(summarize_artifact(meta))
        except ApiError as err:
            artifacts.append({"id": artifact_id, "error": str(err)})
    return artifacts


def command_chat(args):
    preset_slug = args.preset
    route = None
    if args.auto_preset:
        if preset_slug:
            raise ConfigurationError("--auto-preset and --preset are exclusive")
        route = route_preset(args.message, args.activity_id)
        preset_slug = route.get("presetSlug")
        log("Auto preset: %s (%s, p=%.2f)" % (
            preset_slug, route.get("reason"), route.get("probability") or 0))
    artifact_ids = parse_id_list(args.artifact_ids, "--artifact-ids") \
        if args.artifact_ids else []
    allowed_tools = parse_csv(args.allowed_tools) if args.allowed_tools else []
    if args.activity_id is not None:
        activity_id = args.activity_id
    else:
        workspace_id = resolve_workspace_id(args.workspace_id)
        activity = create_activity(
            workspace_id, args.title, args.description, preset_slug
        )
        activity_id = activity["id"]
        log("Created Brain activity %d (%s)" % (activity_id, activity.get("title")))
    uploaded = []
    if args.upload:
        uploaded = upload_artifacts(activity_id, args.upload)
        artifact_ids += [artifact["id"] for artifact in uploaded]
        log("Uploaded %s to activity %d" % (
            ", ".join("#%s %s" % (a["id"], a["title"]) for a in uploaded),
            activity_id,
        ))
    sent = send_message(
        activity_id, args.message, preset_slug, artifact_ids, allowed_tools,
        args.system_prompt,
    )
    user_message_id = sent.get("messageId")
    log("Sent message %s to activity %d" % (user_message_id, activity_id))
    result = {
        "activityId": activity_id,
        "userMessageId": user_message_id,
        "executionActivityId": sent.get("executionActivityId"),
    }
    if uploaded:
        result["uploadedArtifacts"] = uploaded
    if route:
        result["autoPreset"] = route
    if args.no_wait:
        result["note"] = (
            "Not waiting. Poll with: messages --activity-id %d" % activity_id
        )
        emit(result)
        return
    reply = monitor_assistant(
        activity_id, user_message_id, args.timeout, args.poll_interval
    )
    content_limit = 1_000_000 if args.full else 4000
    result["assistant"] = summarize_message(reply, content_limit)
    result["outcome"] = reply.get("status")
    result["artifacts"] = resolve_generated_artifacts(reply)
    emit(result)


def command_create(args):
    workspace_id = resolve_workspace_id(args.workspace_id)
    activity = create_activity(
        workspace_id, args.title, args.description, args.preset
    )
    emit(summarize_activity(activity))


def fetch_execution_logs(execution_activity_id):
    """Raw agent log events of one execution run (a message's executionActivityId).

    The logs route belongs to the ChikaDev activities controller, which sits at
    the server root (`/activities/:id/logs`), not under `/api` like brain routes.
    """
    logs = http_request(
        "GET", get_root_url() + "/activities/%d/logs" % execution_activity_id
    )
    if isinstance(logs, dict):
        logs = logs.get("logs") or logs.get("data") or []
    return logs if isinstance(logs, list) else []


def _tool_result_text(block):
    content = block.get("content")
    if isinstance(content, list):
        parts = [
            part.get("text", "") if isinstance(part, dict) else str(part)
            for part in content
        ]
        return "\n".join(parts)
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def summarize_log_events(events, result_limit):
    """Condense raw agent events into an ordered trace of text / tool calls / results.

    Each assistant text block, tool_use (name + input) and tool_result (truncated
    to `result_limit` chars) becomes one step; plain status strings (e.g.
    "Initializing...") are kept as `status` steps and the final `result` event
    contributes its usage/cost summary.
    """
    trace = []
    for event in events:
        if not isinstance(event, dict):
            continue
        message = event.get("message")
        if isinstance(message, str):
            trace.append({"type": "status", "text": message})
            continue
        if event.get("type") == "result":
            trace.append({"type": "result", "usage": event.get("usage")})
            continue
        blocks = message.get("content") if isinstance(message, dict) else None
        for block in blocks if isinstance(blocks, list) else []:
            kind = block.get("type")
            if kind == "text":
                trace.append({"type": "text", "text": block.get("text")})
            elif kind == "tool_use":
                trace.append({
                    "type": "tool_call",
                    "id": block.get("id"),
                    "tool": block.get("name"),
                    "input": block.get("input"),
                })
            elif kind == "tool_result":
                trace.append({
                    "type": "tool_result",
                    "toolUseId": block.get("tool_use_id"),
                    "isError": bool(block.get("is_error")),
                    "content": truncate(_tool_result_text(block), result_limit),
                })
    return trace


def command_messages(args):
    messages = api_get("/brain/activities/%d/messages" % args.activity_id)
    if args.role:
        messages = [m for m in messages if m.get("role") == args.role]
    if args.message_id:
        messages = [m for m in messages if m.get("id") == args.message_id]
    content_limit = 1_000_000 if args.full else 4000
    output = []
    for message in messages:
        summary = summarize_message(message, content_limit)
        execution_id = message.get("executionActivityId")
        summary["executionActivityId"] = execution_id
        # A user message and its reply share one execution run; attach it once.
        if args.logs and execution_id and message.get("role") == "assistant":
            events = fetch_execution_logs(execution_id)
            summary["agentLogs"] = (
                events if args.raw_logs
                else summarize_log_events(events, 1_000_000 if args.full else 500)
            )
        output.append(summary)
    emit(output)


def command_activity(args):
    activity = api_get("/brain/activities/%d" % args.activity_id)
    emit(activity if args.full else summarize_activity(activity))


def command_list(args):
    workspace_id = resolve_workspace_id(args.workspace_id)
    path = "/brain/activities?workspaceId=%d" % workspace_id
    if args.status:
        path += "&status=%s" % args.status
    created_by = resolve_user_id(args.created_by)
    if created_by is not None:
        path += "&createdBy=%d" % created_by
    if args.search:
        path += "&search=%s" % urllib.request.quote(args.search)
    activities = api_get(path)
    emit([summarize_activity(activity) for activity in activities])


def command_presets(args):
    presets = api_get("/brain/presets")
    if args.full:
        emit(presets)
        return
    emit([
        {
            "id": preset.get("id"),
            "slug": preset.get("slug"),
            "name": preset.get("name"),
            "description": preset.get("description"),
            "isBuiltIn": preset.get("isBuiltIn"),
        }
        for preset in presets
    ])


def command_route_preset(args):
    emit(route_preset(args.message, args.activity_id, args.current_preset))


def fetch_preset(preset_ref):
    """A preset by numeric id or slug (slugs resolve through the preset list)."""
    if str(preset_ref).isdigit():
        return api_get("/brain/presets/%s" % preset_ref)
    matches = [p for p in api_get("/brain/presets") if p.get("slug") == preset_ref]
    if not matches:
        raise ConfigurationError("No preset with slug '%s'." % preset_ref)
    return api_get("/brain/presets/%s" % matches[0]["id"])


def pick_preset_fields(source):
    return {key: source[key] for key in PRESET_FIELDS if source.get(key) is not None}


def read_json_file(path):
    handle = sys.stdin if path == "-" else open(path, encoding="utf-8")
    try:
        return json.load(handle)
    finally:
        if handle is not sys.stdin:
            handle.close()


def build_transcript(activity_id):
    """A condensed transcript of a conversation, oldest first, within budget."""
    lines = []
    for message in api_get("/brain/activities/%d/messages" % activity_id):
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content") or ""
        if role == "assistant":
            content = truncate(content, TRANSCRIPT_ASSISTANT_CHAR_LIMIT)
        lines.append("### %s\n%s" % (role.upper(), content))
    transcript = "\n\n".join(lines)
    if len(transcript) > TRANSCRIPT_CHAR_BUDGET:
        transcript = "[earlier messages trimmed]\n" + transcript[-TRANSCRIPT_CHAR_BUDGET:]
    return transcript


def build_generation_prompt(args):
    prompt = args.prompt or ""
    if args.prompt_file:
        with open(args.prompt_file, encoding="utf-8") as handle:
            prompt = (prompt + "\n\n" + handle.read()).strip()
    if args.from_activity:
        prompt = (
            "Design a reusable preset that performs, unattended, the process "
            "this Brain conversation worked through. Generalize the specifics "
            "(ids, names, dates) into inputs the prompt will supply; keep the "
            "data sources, tools, skills and checks that the conversation "
            "actually needed.\n\n%s\n\n## Conversation (activity %d)\n\n%s"
            % (prompt, args.from_activity, build_transcript(args.from_activity))
        )
    if not prompt.strip():
        raise ConfigurationError(
            "Describe the preset with --prompt / --prompt-file, or base it on "
            "a conversation with --from-activity."
        )
    return prompt


def wait_for_generation(generation_id, timeout_seconds, poll_interval):
    deadline = time.time() + timeout_seconds
    path = "/brain/presets/generate-ai/%d/result" % generation_id
    while True:
        result = api_get(path)
        if result.get("status") in TERMINAL_GENERATION_STATUSES:
            return result
        if time.time() >= deadline:
            raise ConfigurationError(
                "Timed out after %ds waiting for preset generation %d; it is "
                "still running. Re-check with: generate-preset-result --id %d"
                % (timeout_seconds, generation_id, generation_id)
            )
        log("Preset generation %d still running…" % generation_id)
        time.sleep(poll_interval)


def save_preset(draft, existing, change_description):
    """Create a preset from a draft, or update `existing` with it."""
    fields = pick_preset_fields(draft)
    if existing:
        fields.pop("slug", None)
        if change_description:
            fields["changeDescription"] = change_description
        return api_put("/brain/presets/%d" % existing["id"], fields)
    return api_post("/brain/presets", fields)


def command_preset(args):
    preset = fetch_preset(args.id)
    emit(preset if args.full else pick_preset_fields(preset) | {"id": preset.get("id")})


def command_generate_preset(args):
    workspace_id = resolve_workspace_id(args.workspace_id)
    existing = fetch_preset(args.from_preset) if args.from_preset else None
    body = {"userPrompt": build_generation_prompt(args), "workspaceId": workspace_id}
    if existing:
        body["existingPreset"] = pick_preset_fields(existing)
    started = api_post("/brain/presets/generate-ai", body)
    generation_id = started["executionActivityId"]
    log("Preset generation %d started." % generation_id)
    if args.no_wait:
        emit({"generationId": generation_id, "status": "running"})
        return
    result = wait_for_generation(generation_id, args.timeout, args.poll_interval)
    output = {"generationId": generation_id, **result}
    if result.get("status") == "completed" and args.save:
        output["saved"] = save_preset(result["preset"], existing, args.change_description)
    emit(output)


def command_generate_preset_result(args):
    emit(api_get("/brain/presets/generate-ai/%d/result" % args.id))


def command_create_preset(args):
    draft = read_json_file(args.file)
    draft = draft.get("preset", draft)  # accept generate-preset output as-is
    for key in ("name", "slug", "description", "icon"):
        if getattr(args, key):
            draft[key] = getattr(args, key)
    emit(save_preset(draft, None, None))


def command_update_preset(args):
    existing = fetch_preset(args.id)
    patch = read_json_file(args.file)
    patch = patch.get("preset", patch)
    emit(save_preset(patch, existing, args.change_description))


def command_artifact(args):
    if args.export:
        body = {"format": args.export}
        emit(http_request(
            "POST", get_base_url() + "/brain/artifacts/%d/export" % args.id, body
        ))
        return
    suffix = "/meta" if args.meta else ""
    emit(api_get("/brain/artifacts/%d%s" % (args.id, suffix)))


def command_upload_artifact(args):
    artifacts = upload_artifacts(args.activity_id, args.file, args.message_id)
    emit({
        "activityId": args.activity_id,
        "artifacts": artifacts,
        "pinned": True,
        "next": "Reference them in a turn with: chat --activity-id %d "
                "--artifact-ids %s --message ..." % (
                    args.activity_id,
                    ",".join(str(a["id"]) for a in artifacts),
                ),
    })


def command_resources(args):
    emit(api_get("/brain/activities/%d/resources" % args.activity_id))


def command_pinned_artifacts(args):
    artifact_ids = api_get(
        "/brain/activities/%d/pinned-artifacts" % args.activity_id
    )
    result = {"activityId": args.activity_id, "artifactIds": artifact_ids}
    if args.resolve:
        result["artifacts"] = [
            summarize_artifact(api_get("/brain/artifacts/%d/meta" % int(aid)))
            for aid in (artifact_ids or [])
        ]
    emit(result)


def command_test_auth(args):
    token_source = (
        "CHIKABASE_USER_ACCESS_KEY"
        if os.environ.get("CHIKABASE_USER_ACCESS_KEY")
        else "CHIKABASE_USER_EMAIL/CHIKABASE_USER_PASS login"
    )
    get_token()
    workspace_id = resolve_workspace_id(args.workspace_id)
    presets = api_get("/brain/presets")
    emit({
        "ok": True,
        "baseUrl": get_base_url(),
        "authVia": token_source,
        "workspaceId": workspace_id,
        "visiblePresets": len(presets) if isinstance(presets, list) else None,
    })


def add_workspace_flag(parser):
    parser.add_argument(
        "--workspace-id", type=int,
        help="Workspace id (default: CHIKABASE_WORKSPACE_ID / login default)",
    )


def add_wait_flags(parser):
    parser.add_argument(
        "--timeout", type=int, default=DEFAULT_WAIT_TIMEOUT_SECONDS,
        help="Max seconds to wait (default %d)" % DEFAULT_WAIT_TIMEOUT_SECONDS,
    )
    parser.add_argument(
        "--poll-interval", type=int, default=DEFAULT_POLL_INTERVAL_SECONDS,
        help="Seconds between polls (default %d)" % DEFAULT_POLL_INTERVAL_SECONDS,
    )


def add_full_flag(parser, help_text):
    parser.add_argument("--full", action="store_true", help=help_text)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="brain_activity.py",
        description="Drive Chika Brain conversations via the Chikabase API.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    chat_parser = subparsers.add_parser(
        "chat",
        help="Start (or continue) a conversation, send a message, watch the "
             "agent, and print its reply (the headline command)",
    )
    chat_parser.add_argument("--message", required=True, help="Message to send")
    chat_parser.add_argument(
        "--activity-id", type=int,
        help="Continue this activity instead of creating a new one",
    )
    chat_parser.add_argument(
        "--title", help="Title for the new activity (auto-generated if omitted)"
    )
    chat_parser.add_argument("--description", help="Description for a new activity")
    chat_parser.add_argument(
        "--preset", help="Preset slug (see the `presets` command)"
    )
    chat_parser.add_argument(
        "--auto-preset", action="store_true",
        help="Let Auto mode pick the preset for this message (see route-preset)",
    )
    chat_parser.add_argument(
        "--artifact-ids",
        help="Comma-separated artifact ids to attach as context for this turn",
    )
    chat_parser.add_argument(
        "--upload", action="append", metavar="PATH",
        help="Upload a local file as an artifact of the activity and attach it "
             "to this message (repeatable)",
    )
    chat_parser.add_argument(
        "--allowed-tools",
        help="Comma-separated tool names to restrict this turn to",
    )
    chat_parser.add_argument(
        "--system-prompt", help="System-prompt override for this turn"
    )
    chat_parser.add_argument(
        "--no-wait", action="store_true",
        help="Send without monitoring; print the ids and return immediately",
    )
    add_full_flag(chat_parser, "Print the full assistant reply (no truncation)")
    add_workspace_flag(chat_parser)
    add_wait_flags(chat_parser)
    chat_parser.set_defaults(handler=command_chat)
    create_parser = subparsers.add_parser(
        "create", help="Create an empty activity (no message)"
    )
    create_parser.add_argument("--title")
    create_parser.add_argument("--description")
    create_parser.add_argument("--preset", help="Preset slug")
    add_workspace_flag(create_parser)
    create_parser.set_defaults(handler=command_create)
    messages_parser = subparsers.add_parser(
        "messages", help="Fetch the messages of an activity"
    )
    messages_parser.add_argument("--activity-id", type=int, required=True)
    messages_parser.add_argument(
        "--role", choices=["user", "assistant", "system"],
        help="Only messages with this role",
    )
    messages_parser.add_argument(
        "--message-id", type=int, help="Only the message with this id",
    )
    messages_parser.add_argument(
        "--logs", action="store_true",
        help="Attach each message's agent execution logs (tool calls, inputs, "
        "results) as `agentLogs`",
    )
    messages_parser.add_argument(
        "--raw-logs", action="store_true",
        help="With --logs, attach the raw log events instead of the condensed trace",
    )
    add_full_flag(
        messages_parser,
        "Print full message content and tool results (no truncation)",
    )
    messages_parser.set_defaults(handler=command_messages)
    activity_parser = subparsers.add_parser(
        "activity", help="Get one activity's details"
    )
    activity_parser.add_argument("--activity-id", type=int, required=True)
    add_full_flag(activity_parser, "Print the raw activity (all fields)")
    activity_parser.set_defaults(handler=command_activity)
    list_parser = subparsers.add_parser(
        "list", help="List activities in a workspace"
    )
    list_parser.add_argument("--status", choices=["active", "archived", "draft"])
    list_parser.add_argument(
        "--created-by", metavar="USER",
        help="Only this user's activities: a numeric id, or an email/name "
             "substring resolved against the org (must be unique)",
    )
    list_parser.add_argument("--search", help="Filter by title/description text")
    add_workspace_flag(list_parser)
    list_parser.set_defaults(handler=command_list)
    presets_parser = subparsers.add_parser(
        "presets", help="List available presets (slug + name + description)"
    )
    add_full_flag(presets_parser, "Print full preset objects")
    presets_parser.set_defaults(handler=command_presets)
    preset_parser = subparsers.add_parser(
        "preset", help="One preset's full configuration (by id or slug)"
    )
    preset_parser.add_argument("--id", required=True, help="Preset id or slug")
    add_full_flag(preset_parser, "Print the raw preset record")
    preset_parser.set_defaults(handler=command_preset)
    generate_parser = subparsers.add_parser(
        "generate-preset",
        help="Draft a preset with Chikabase's AI preset generator (optionally "
             "from a conversation, or refining an existing preset); --save stores it",
    )
    generate_parser.add_argument("--prompt", help="What the preset should do")
    generate_parser.add_argument("--prompt-file", help="Read the description from a file")
    generate_parser.add_argument(
        "--from-activity", type=int,
        help="Base the preset on this Brain conversation's process",
    )
    generate_parser.add_argument(
        "--from-preset",
        help="Refine this preset (id or slug); with --save it is updated in place",
    )
    generate_parser.add_argument(
        "--save", action="store_true",
        help="Store the result (create, or update the --from-preset preset)",
    )
    generate_parser.add_argument(
        "--change-description", help="Version note when --save updates a preset"
    )
    generate_parser.add_argument(
        "--no-wait", action="store_true",
        help="Return the generation id without waiting",
    )
    add_workspace_flag(generate_parser)
    add_wait_flags(generate_parser)
    generate_parser.set_defaults(
        handler=command_generate_preset, timeout=DEFAULT_GENERATION_TIMEOUT_SECONDS
    )
    generation_result_parser = subparsers.add_parser(
        "generate-preset-result", help="Check a preset generation by id"
    )
    generation_result_parser.add_argument("--id", type=int, required=True)
    generation_result_parser.set_defaults(handler=command_generate_preset_result)
    create_preset_parser = subparsers.add_parser(
        "create-preset",
        help="Create a preset from a JSON draft (generate-preset output works as-is)",
    )
    create_preset_parser.add_argument("--file", required=True, help="Draft JSON ('-' = stdin)")
    create_preset_parser.add_argument("--name", help="Override the draft's name")
    create_preset_parser.add_argument("--slug", help="Override the draft's slug")
    create_preset_parser.add_argument("--description", help="Override the description")
    create_preset_parser.add_argument("--icon", help="Override the icon")
    create_preset_parser.set_defaults(handler=command_create_preset)
    update_preset_parser = subparsers.add_parser(
        "update-preset", help="Update a preset from a JSON patch (a new version)"
    )
    update_preset_parser.add_argument("--id", required=True, help="Preset id or slug")
    update_preset_parser.add_argument("--file", required=True, help="Patch JSON ('-' = stdin)")
    update_preset_parser.add_argument("--change-description", help="Version note")
    update_preset_parser.set_defaults(handler=command_update_preset)
    artifact_parser = subparsers.add_parser(
        "artifact", help="Fetch an artifact by id"
    )
    artifact_parser.add_argument("--id", type=int, required=True)
    artifact_parser.add_argument(
        "--meta", action="store_true",
        help="Metadata only (title/type), without the content body",
    )
    artifact_parser.add_argument(
        "--export", choices=["raw", "json", "markdown"],
        help="Export the artifact in this format instead of the raw record",
    )
    artifact_parser.set_defaults(handler=command_artifact)
    upload_parser = subparsers.add_parser(
        "upload-artifact",
        help="Upload local files as artifacts of an activity (pinned to it)",
    )
    upload_parser.add_argument("--activity-id", type=int, required=True)
    upload_parser.add_argument(
        "--file", action="append", required=True, metavar="PATH",
        help="File to upload (repeatable; max %d files, %d MB each)"
             % (MAX_UPLOAD_FILES, MAX_UPLOAD_FILE_SIZE // (1024 * 1024)),
    )
    upload_parser.add_argument(
        "--message-id", type=int,
        help="Pin on the conversation branch of this message (default: newest)",
    )
    upload_parser.set_defaults(handler=command_upload_artifact)
    resources_parser = subparsers.add_parser(
        "resources", help="List resources (files/APIs/searches) used in an activity"
    )
    resources_parser.add_argument("--activity-id", type=int, required=True)
    resources_parser.set_defaults(handler=command_resources)
    pinned_parser = subparsers.add_parser(
        "pinned-artifacts", help="List an activity's pinned artifact ids"
    )
    pinned_parser.add_argument("--activity-id", type=int, required=True)
    pinned_parser.add_argument(
        "--resolve", action="store_true",
        help="Also fetch each artifact's metadata (title/type)",
    )
    pinned_parser.set_defaults(handler=command_pinned_artifacts)
    route_parser = subparsers.add_parser(
        "route-preset",
        help="Auto mode: which preset should handle a message (nothing is sent)",
    )
    route_parser.add_argument("--message", required=True, help="Message to route")
    route_parser.add_argument(
        "--activity-id", type=int,
        help="Conversation it belongs to (recent turns + current preset as context)",
    )
    route_parser.add_argument(
        "--current-preset", help="Preset slug in use now (overrides the activity's)"
    )
    route_parser.set_defaults(handler=command_route_preset)
    auth_parser = subparsers.add_parser(
        "test-auth", help="Verify credentials and print the resolved context"
    )
    add_workspace_flag(auth_parser)
    auth_parser.set_defaults(handler=command_test_auth)
    return parser


def main():
    args = build_parser().parse_args()
    try:
        args.handler(args)
    except (ConfigurationError, ApiError) as err:
        fail(str(err))


if __name__ == "__main__":
    main()
