---
name: brain-activity
description: "Drive Chika Brain conversations (activities) and presets through the Chikabase REST API. Use whenever the user wants to talk to the Brain agent programmatically — start or continue a Brain conversation, send it a message and wait for the reply, run a preset against a question, or let Auto mode pick the best preset for a message — or upload local files (a CSV, a report, logs) as artifacts of a conversation and hand them to the agent, or read one back by id: its messages, the agent's tool-call logs (where did that answer come from), artifacts, resources, or the workspace's conversation list. Also reads, creates and edits presets, including AI-generating a preset from a description or from a finished conversation (make a preset out of what we just did). The headline `chat` command creates or continues an activity, sends a message, monitors the agent until it finishes, and prints the reply plus generated artifacts. Trigger on any mention of Brain conversations, activities or sessions, monitoring a Brain run, Brain messages or artifacts by id, uploading or attaching a file to a Brain conversation, or creating, generating or editing a Brain preset, or which preset fits a question."
---

# Brain Activity

Drive Chika Brain "activities" (AI conversations) via one Python CLI
(`scripts/brain_activity.py`): create a conversation, send a message, watch the
agent respond, and read conversations/messages/artifacts back by id.

A Brain reply is **asynchronous** — sending a message returns a user-message id
immediately and the assistant answer is produced in the background. The `chat`
command hides that: it polls until the assistant message leaves the `streaming`
state, so one call returns the finished reply.

## Auth

A bearer token is resolved in this order:

1. `CHIKABASE_USER_ACCESS_KEY` — injected in Chika Brain sessions; used as-is.
2. Else email/password login — set `CHIKABASE_USER_EMAIL` +
   `CHIKABASE_USER_PASS`; the CLI calls `POST /auth/login`, uses the returned
   token for the run, and adopts your default workspace.

Also: `CHIKABASE_BASE_URL` — the **server root** every route is concatenated
onto (`https://chikabase.payme.io/api` for the hosted proxy,
`http://localhost:3000` for a direct local backend; defaults to the latter) —
and `CHIKABASE_WORKSPACE_ID` (override per call with `--workspace-id`). No
third-party libraries. Check everything with:

```bash
python3 scripts/brain_activity.py test-auth
```

## Headline command — `chat`

Create-or-continue, then monitor. Give it a message; it creates a new activity
(or continues `--activity-id`), sends the message, watches the agent, and prints
the reply.

```bash
S=scripts/brain_activity.py

# New conversation with a preset; wait and print the full reply.
python3 $S chat --preset qa-analyst --full \
  --message "What are the most common withdrawal support questions?"

# Not sure which preset? Let Auto mode pick it for this message.
python3 $S chat --auto-preset --full \
  --message "How many withdrawals failed yesterday, and why?"

# Continue an existing conversation (threads onto its latest message).
python3 $S chat --activity-id 42 --message "Now group those by product area."

# Attach context artifacts and restrict tools for this turn.
python3 $S chat --activity-id 42 --artifact-ids 588,591 \
  --allowed-tools knowledge_search,sql_query \
  --message "Cross-check the numbers against artifact 591."

# Upload local files into the conversation and attach them to this message.
python3 $S chat --activity-id 42 --upload ./findings.csv --upload ./notes.md \
  --message "Reconcile the totals in findings.csv with your summary."

# Send without monitoring; just return the ids.
python3 $S chat --activity-id 42 --no-wait --message "Draft a summary."
```

Flow: creates the activity when `--activity-id` is omitted (`--preset` sets its
system prompt, `--title` skips the auto title) → sends the message → **monitors**
unless `--no-wait`, polling the messages and logging each status change and
resource bump to stderr, returning when the reply is `completed`/`error`/
`aborted` (timeout 900s; tune `--timeout`/`--poll-interval`) → prints JSON:
`activityId`, `userMessageId`, `outcome`, the `assistant` message, and generated
`artifacts`. Reply content truncates at 4000 chars unless `--full`. With
`--upload`, the files are uploaded to the activity (a new one too) before the
message is sent, their ids join `--artifact-ids`, and the output lists them as
`uploadedArtifacts`.

## Upload files as artifacts

Put a local file into a conversation so the agent (and the people reading the
activity in Chikabase) can use it: data you pulled elsewhere, a report, a log
excerpt.

```bash
python3 $S upload-artifact --activity-id 42 --file ./findings.csv
python3 $S upload-artifact --activity-id 42 --file a.csv --file b.md --message-id 7
```

`POST /brain/activities/:id/artifacts/upload` (multipart, field `files`). Each
file becomes an artifact titled after the file name, stored at
`.artifacts/<file name>` and **pinned** to the activity, which links it to the
conversation; uploading a file with the same name again pins the new version
and unpins the old one. `--message-id` pins on that message's branch of the
conversation instead of the newest one. Limits: 20 files per call, 25 MB each
(checked before sending). Output: `{activityId, artifacts: [{id, title, type,
filePath, activityId}], pinned, next}`. A pinned artifact is available to the
agent, but to point a turn at it pass its id with `chat --artifact-ids`, or
upload and send in one step with `chat --upload`.

## Auto preset — which preset fits a message?

`POST /brain/presets/route` is Chikabase's **Auto** mode (the ✨ Auto option in
the Brain composer). It reads the message, the conversation's last few turns
and every preset you can see, and returns the one that should handle it. It is
routing only: nothing is sent or saved, and the message API is unchanged.

```bash
python3 $S route-preset --message "Write Playwright tests for the refund page"
python3 $S route-preset --activity-id 42 --message "and for yesterday?"   # in context
python3 $S chat --activity-id 42 --auto-preset --message "Now draft the Jira ticket"
```

Output: `{presetSlug, reason, probability}`. `reason` is `matched` (a preset
clearly fits), `follow-up` (the message continues the current task, so the
current preset is kept), `uncertain-kept-current` (nothing clearly fits; kept
the current preset) or `best-guess` (nothing clearly fits and there was no
current preset). With `--activity-id`, the current preset is the one on the
conversation's latest user message. `chat --auto-preset` routes first, sends
with the chosen slug, and adds the route as `autoPreset` to its output; it
cannot be combined with `--preset`. A `503` means Auto mode isn't configured on
that server (`TYPESAFE_API_KEY`); pick a preset with `--preset` instead.

## Read conversations back

```bash
python3 $S messages --activity-id 42                 # whole conversation
python3 $S messages --activity-id 42 --role assistant --full
python3 $S messages --activity-id 42 --logs          # + agent tool-call trace per reply
python3 $S messages --activity-id 42 --message-id 7 --logs --full   # one reply, untruncated
python3 $S activity --activity-id 42                 # metadata (+ --full for raw)
python3 $S list --status active                      # workspace activities
python3 $S list --search withdrawals                 # free-text over title/description
python3 $S list --created-by omer@payme.io           # by user: email, name, or id
python3 $S list --created-by omer --search refund     # substrings resolve if unique; filters combine
python3 $S artifact --id 591 --meta                  # or: (raw) / --export markdown
python3 $S resources --activity-id 42                # files/APIs/searches touched
python3 $S pinned-artifacts --activity-id 42 --resolve
python3 $S presets                                   # slugs for --preset (--full for detail)
```

### Agent logs — where did an answer come from?

`messages --logs` attaches `agentLogs` to each **assistant** message: the
ordered trace of the run that produced it (fetched from
`GET /activities/<executionActivityId>/logs`). Steps are `text` (agent
narration), `tool_call` (`tool` + `input`), `tool_result` (`content`, truncated
to 500 chars unless `--full`), `status`, and a final `result` with token usage
and cost. Use it to audit a claim: which knowledge-base pages, files, SQL, or
web fetches the agent actually read — and which facts came from none of them.
`--raw-logs` returns the unprocessed events instead.

## Presets — read, generate, save

A preset is the agent's standing setup: system prompt, allowed tools and skills
(`pluginRefs`). The `brain-automations` skill runs presets unattended, so most
new automations start here.

```bash
python3 $S preset --id 31                 # full configuration (id or slug)

# AI-generate a draft (Chikabase's preset generator, ~1-2 min). Not saved yet.
python3 $S generate-preset --prompt "Daily digest of failed withdrawals, posted to Slack"

# Turn a finished conversation into a reusable preset.
python3 $S generate-preset --from-activity 42 \
  --prompt "Run it for any MPL given in the prompt; post the result to the Jira issue"

# Refine an existing preset; --save updates it in place as a new version.
python3 $S generate-preset --from-preset 31 --prompt "Also check Kibana" \
  --save --change-description "Adds Kibana checks"

# Save a reviewed draft (generate-preset output is accepted as-is), or patch one.
python3 $S create-preset --file draft.json --slug failed-withdrawals-digest
python3 $S update-preset --id 31 --file patch.json --change-description "Tighter prompt"
```

`generate-preset` prints `{generationId, status, preset}`; show the user the
draft before saving it. `--from-activity` hands the generator a condensed
transcript (user messages plus trimmed replies), so the preset keeps the sources
and steps the conversation actually used. A long generation can be checked
later with `generate-preset-result --id <generationId>`. Slugs are unique per
organization; pass `--slug` when the generated one is taken.

## Command summary

| Command | Description |
|---------|-------------|
| `chat --message <text> [--preset slug \| --auto-preset] [--upload PATH …]` | Create/continue a conversation, monitor the agent, print the reply |
| `route-preset --message <text> [--activity-id N] [--current-preset slug]` | Auto mode: which preset should handle a message (sends nothing) |
| `create [--title] [--preset] [--description]` | Create an empty activity, no message |
| `messages --activity-id N [--role] [--message-id] [--logs [--raw-logs]] [--full]` | A conversation's messages; `--logs` adds each reply's agent trace |
| `activity --activity-id N [--full]` | One activity's details |
| `list [--status] [--created-by id\|email\|name] [--search text] [--workspace-id]` | Activities in a workspace (filters combine; `--created-by` resolves a unique email/name) |
| `presets [--full]` | Available presets (slug + name + description) |
| `preset --id id\|slug [--full]` | One preset's configuration |
| `generate-preset [--prompt] [--prompt-file] [--from-activity N] [--from-preset id] [--save] [--no-wait]` | AI-generate a preset draft (optionally save it) |
| `generate-preset-result --id N` | Check a generation |
| `create-preset --file draft.json [--name] [--slug] [--description] [--icon]` | Save a draft as a new preset |
| `update-preset --id id\|slug --file patch.json [--change-description]` | Update a preset (new version) |
| `upload-artifact --activity-id N --file PATH [--file PATH …] [--message-id N]` | Upload local files as artifacts, pinned to the activity |
| `artifact --id N [--meta] [--export raw\|json\|markdown]` | Fetch an artifact |
| `resources --activity-id N` | Resources used in an activity |
| `pinned-artifacts --activity-id N [--resolve]` | Pinned artifact ids (+ meta) |
| `test-auth` | Verify credentials and print the resolved context |

## Errors

JSON on stdout; progress and errors on stderr with a non-zero exit.

- **no credentials** — export `CHIKABASE_USER_ACCESS_KEY`, or
  `CHIKABASE_USER_EMAIL`+`CHIKABASE_USER_PASS`.
- **no workspace id** — pass `--workspace-id` or set `CHIKABASE_WORKSPACE_ID`.
- **API error 401** — token expired or bad login; re-run in a live session.
- **Not a file / larger than the 25 MB upload limit** — `upload-artifact` and
  `chat --upload` check paths and sizes before sending anything.
- **Timed out … waiting for the assistant reply** — the agent is still running,
  not lost; re-check with `messages --activity-id N` or raise `--timeout`.
