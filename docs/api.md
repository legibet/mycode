# Server API

Base prefix: `/api`. All endpoints are defined in `cli/src/mycode_cli/server/routers/`.

## Serving and CORS

`mycode web` serves packaged static assets and does not enable CORS. `mycode web --dev` starts the API-only app for Vite development and allows only `http://localhost:5173` and `http://127.0.0.1:5173`.

Each application lifespan owns its session store and run manager. `mycode web` configures Uvicorn logging, including reload workers; importing the app leaves logging unchanged.

On exit, Uvicorn drains requests up to `timeout_graceful_shutdown` in `main.py::web()`, then cancels remaining requests, including SSE. Lifespan shutdown calls `RunManager.aclose()`. The drain timeout does not bound run cleanup; synchronous tools follow [SDK cancellation semantics](sdk.md#cancellation).

## Chat

### `POST /api/chat`

Start an agent run. Returns JSON immediately while the run streams asynchronously.

Request body (`ChatRequest`, `cli/src/mycode_cli/server/schemas.py`):

```json
{
  "message": "...",
  "input": null,
  "session_id": "default",
  "provider": "anthropic",
  "model": "claude-sonnet-5",
  "cwd": "/path/to/workspace",
  "reasoning_effort": "medium",
  "rewind_to": null
}
```

Exactly one of `message` or `input` is required.

- `provider` — provider id or configured alias name
- `reasoning_effort` — request-level effort; omit the field, or send `null`/`"auto"`, to leave effort unspecified
- `rewind_to` — visible message index to rewind to before sending the new message; target must be a real user message (a wake message made of background job notifications is not one). The rewind kills the session's background jobs and drops their undelivered results before the marker lands
- A standalone `/<skill-name>` token adds the matching skill for `cwd`. The message prepends a hidden snapshot containing the frontmatter-free skill body, source path, and base directory, then keeps the original user text. Other slash tokens are sent as text.

Structured `input` uses `ChatInputBlock`:

```json
[
  {"type": "text", "text": "describe this"},
  {"type": "text", "text": "print('hi')", "name": "main.py", "is_attachment": true},
  {"type": "image", "path": "cat.png"},
  {"type": "image", "data": "<base64>", "name": "cat.png"},
  {"type": "document", "path": "report.pdf"},
  {"type": "document", "data": "<base64>", "name": "report.pdf"}
]
```

- `type: "text"` — uses `text`
- `type: "text"` with `is_attachment=true` — an uploaded UTF-8 text file in `text`
- `type: "image"` or `"document"` with `data` — an uploaded image or PDF as base64
- Any block with `path` — a file the server reads. `is_attachment=true` confines the path to `cwd`, and a `text` block with `path` requires it and takes no `text`. The server picks the block from the file's content at send time, whatever `type` says.
- Every attachment becomes the block `docs/tools.md` (Attachments) gives for it under the resolved model. An upload the message does not hold whole (text over one `read` window, an image or PDF that is not included) is saved to `<tool_output_dir>/upload-<id>` when the message is accepted, and the block cites that file.
- A `path` that is not a file or, with `is_attachment=true`, is outside `cwd` returns `400`, and so does `data` that is not base64.

Response:

```json
{
  "run": { "id": "...", "session_id": "...", "kind": "chat", "status": "running", "last_seq": 0 },
  "session": { "id": "...", "title": "...", ... },
  "message": { "role": "user", "content": [...], "meta": {...} }
}
```

`run.kind` is `"chat"` for `/api/chat` runs, `"compact"` for `/api/sessions/{id}/compact` runs, and `"agent"` for a subagent turn the `agent` tool starts (Run Manager); an agent run's `session_id` is `<parent id>/<child id>`. `message` is the user message as the run received it; the first message of a run has no `user_message` event, so this is where a client learns what else it carried.

Error responses:

- `422` — invalid request shape, such as missing `message`/`input`, both `message` and `input`, or invalid inline media fields; body is FastAPI validation detail (`{"detail": [...]}`)
- `400` — unsupported `reasoning_effort`; body explains whether the model takes no effort or which values it supports
- `400` — invalid `rewind_to`; body is `{"detail": "..."}`
- `400` — missing or invalid `cwd`; body is `{"detail": "Working directory does not exist: ..."}`
- `409` — session already has a running task; body is `{"detail": {"message": "...", "run": {...}}}`
- `409` — another process has the session open (`docs/sessions.md`, Session Lock); body is `{"detail": {"message": "..."}}` with no `run`
- `500` — provider resolution errors currently bubble up as internal server error in this route

A user message ends a Stop: wakes held by a cancelled run are allowed again, and the results of background jobs waiting in the session are prepended to the message as job notification blocks (`docs/sessions.md`, `docs/tools.md`), ahead of skill snapshots and attachments. The response `message` shows them. The results are taken right before the run starts, so a request that fails earlier leaves them for the next one. The request's provider, model, effort and `cwd` become the configuration of this session's later wake runs.

### `GET /api/events`

A long-lived SSE stream of run and background command lifecycle events across every session, for a client that must notice runs it did not start: a background command finishing in an idle session wakes it with a new run. The stream opens with a `: connected` comment, so the client sees the connection open as soon as the subscription exists. Each event is one `data:` line of JSON; a `: ping` comment is sent every 15 seconds while nothing happens. There is no `seq` and no replay: a client syncs the session it shows when it connects or reconnects, then follows the events.

| event          | payload                                                      |
| -------------- | ------------------------------------------------------------ |
| `run_started`  | `{"type": "run_started", "session_id": str, "run": {...}}`   |
| `run_finished` | `{"type": "run_finished", "session_id": str, "run": {...}}`  |
| `job_started`  | `{"type": "job_started", "session_id": str, "job": {...}}`   |
| `job_finished` | `{"type": "job_finished", "session_id": str, "job": {...}}`  |

`run` is the same payload as `active_run` and the run SSE contract is unchanged. A wake run is an ordinary chat run whose user message holds only job notification blocks. Agent runs are announced too, with `session_id` `<parent id>/<child id>` and `run.kind: "agent"`; a client showing the parent session ignores them, and a view of the child uses `run_started` to attach to a turn that started after it loaded. `job` is `BackgroundJobInfo`, the same shape as the session snapshot's `jobs`:

```json
{"id": "<job id>", "tool_use_id": "toolu_x", "name": "bash", "label": "pytest -q", "started_at": "...", "pid": 12345}
{"id": "<job id>", "tool_use_id": "toolu_y", "name": "agent", "label": "Find the config loader", "started_at": "...", "session_id": "<child id>"}
```

`id` identifies the job in the routes below. `tool_use_id` is the call that started the job and `name` that call's tool; `pid` is present for `bash`, `session_id` (the child id) for `agent`. Job events of a session's background agents carry the parent's `session_id`. `job_finished` is sent once the job's result has been handed over, so the wake run it triggers is announced before it; a job killed by `rewind_to`, delete or shutdown is announced the same way.

### `GET /api/runs/{run_id}/stream?after=0`

Stream events for a run as SSE (`text/event-stream`).

- `after` — resume from a sequence number (for reconnects); must be `>= 0`
- Each event is a JSON-encoded `StreamEvent` as an SSE `data:` line
- Stream ends with `data: [DONE]`
- All events carry a monotonically increasing `seq` integer

### `POST /api/runs/{run_id}/cancel`

Cancel a running agent run. Pending permission waits resolve as deny. Returns `{status: "ok", run: {...}}` after the run task finishes. Cancelling a `kind: "agent"` run stops only that subagent turn; its `agent` call returns the cancelled result (`docs/subagents.md`).

### `POST /api/runs/{run_id}/decide`

Resolve a pending tool permission request. The agent's `before_tool` hook blocks until this is called or the run is cancelled.

Request body (`DecideRequest`, `cli/src/mycode_cli/server/schemas.py`):

```json
{
  "request_id": "...",
  "decision": "allow"
}
```

- `decision` — `"allow"` or `"deny"`; `deny` cancels the active run.
- `request_id` — from the matching `permission_request` SSE event.

Returns `{status: "ok"}` on success, `404` if the run or `request_id` is unknown. A blocking subagent's requests are emitted on, and decided through, the parent's chat run; a background subagent never asks.

### `POST /api/runs/{run_id}/steer`

Hand a user message to a running chat. The agent delivers it at the next step boundary: after the running tool batch and its results, before the next provider request. See [Steering a running chat](sdk.md#steering-a-running-chat).

Request body (`PendingInputRequest`, `cli/src/mycode_cli/server/schemas.py`):

```json
{
  "message": "use sqlite",
  "input": null,
  "input_id": "c1"
}
```

- `message` / `input` — same rules as `/api/chat`, including skills and workspace attachments; paths resolve under the run's `cwd`
- `input_id` — required, client-generated opaque string; stored as `meta.input_id` and listed in the delivered message's `meta.input_ids`

Response (`RunResponse`): `{"run": {...}}` once the steer is pending.

Error responses:

- `404` — run not found
- `400` — the run's model does not support an image or PDF in the message; same detail text as `/api/chat`
- `409` — the run is not a chat (a compact or agent run; detail message `run is not a chat`), or is a chat that is finishing, stopping, or finished; body is `{"detail": {"message": "...", "run": {...}}}`. For a chat, the client can queue the message instead. A subagent is steered only by its parent, through `agent` with `resume`

Pending steers merge into one user message with `meta.steer: true`, announced by a `user_message` event.

### `POST /api/sessions/{session_id}/queue`

Queue a user message for the next turn of the session's running chat. Same body and `400` rules as the steer endpoint, checked against the running agent. When the current turn ends normally, all queued messages merge into one user message (`meta.input_ids`, no `meta.steer`), a `user_message` event announces it, and the run continues on the same agent with the run's provider, model, and effort. The turn is recorded in the session catalog when the run takes the queue, so a message removed before then never touches it.

Response (`RunResponse`): `{"run": {...}}`.

- `409` — no chat run is active for the session (none, or a compact run); body is `{"detail": {"message": "..."}}`. The client sends the message normally with `/api/chat`

Queued messages are held in memory only; a cancelled or failed run drops them.

### `DELETE /api/sessions/{session_id}/queue/{input_id}`

Remove a pending queued message. Returns `{"run": {...}}`, or `404` when the item is not pending (delivered, dropped, or no active run).

### `POST /api/sessions/{session_id}/queue/{input_id}/steer`

Move a pending queued message into the current turn as a steer, keeping the message as it was built at enqueue (skills, attachments, workspace files). Returns `{"run": {...}}`.

- `404` — the item is not pending (delivered, dropped, or no active run)
- `409` — the run is not accepting steers; the message stays queued. Body is `{"detail": {"message": "...", "run": {...}}}`

### `POST /api/sessions/{session_id}/compact`

Start a compact run: ask the provider for a summary of the session and append one `compact` marker. No user or assistant turn is created. The run streams over the normal `GET /api/runs/{run_id}/stream` endpoint; success emits a single `compact` event with `trigger: "manual"` after the marker is persisted.

Request body (`CompactRequest`, `cli/src/mycode_cli/server/schemas.py`):

```json
{
  "provider": "anthropic",
  "model": "claude-sonnet-5",
  "reasoning_effort": "medium"
}
```

All fields are optional (config defaults apply) and mean the same as on `/api/chat`. The working directory comes from the session metadata. With the same provider, model and effort as the session's chat requests, the summary request reuses their cached prefix.

Response (`RunResponse`):

```json
{
  "run": { "id": "...", "session_id": "...", "kind": "compact", "status": "running", "last_seq": 0 }
}
```

Error responses:

- `404` — session not found
- `400` — `{"detail": "nothing to compact"}` when no message precedes the newest step or none follows the latest compact marker
- `400` — unsupported `reasoning_effort`, as on `/api/chat`
- `409` — session already has a running task; body is `{"detail": {"message": "...", "run": {...}}}`
- `409` — another process has the session open; body is `{"detail": {"message": "..."}}` with no `run`

Cancellation during the summary request writes no marker. A marker commit already in progress finishes before cancellation is reported. User stop emits `cancelled` with `status: "cancelled"`; failures emit `error` with `status: "failed"`.

### `GET /api/config?cwd=...`

Returns current provider configuration for the web UI.

Response:

```json
{
  "providers": {
    "<provider_name>": {
      "name": "...",
      "models": ["claude-sonnet-5"],
      "reasoning_efforts": {"claude-sonnet-5": ["low", "medium", "high"]},
      "image_input_models": ["claude-sonnet-5"],
      "pdf_input_models": ["claude-sonnet-5"]
    }
  },
  "default": { "provider": "<provider_name>", "model": "claude-sonnet-5" },
  "cwd": "...",
  "cwd_exists": true,
  "project": "...",
  "config_paths": [...],
  "compact_threshold": 0.8,
  "skills": [{"name": "fastapi", "description": "..."}],
  "setup_error": null
}
```

`reasoning_efforts` maps each model to the effort values its endpoint accepts; an empty list means the model has no effort selector (including a generic `openai_chat` provider without `supports_reasoning_effort`). `skills` lists the name and description used by slash completion. Skill paths and contents stay on the server. `compact_threshold` is the effective automatic-compaction threshold for `cwd`; `0` means disabled. `image_input_models` lists models with image input. `pdf_input_models` lists models with PDF input. `default` is the first available provider and its first model. A provider setup error returns status `200`, an empty `providers` object, empty `default` fields, and `setup_error: {"message": "..."}`. A ready setup returns `setup_error: null`.

## Settings

Read and write the **global** config file (`~/.mycode/config.json`). Project-level
`.mycode/config.json` files are not modified by these endpoints; they continue to
override the global file at runtime.

### `GET /api/settings`

Returns the global config plus options for the editor UI.

```json
{
  "path": "/Users/.../.mycode/config.json",
  "exists": true,
  "config": {
    "permission": {"level": "safe", "mode": "ask"},
    "web": {
      "fetch": "local",
      "search": "tavily",
      "tavily": {"api_key": null, "api_key_saved": true}
    },
    "providers": {
      "anthropic": {
        "type": "anthropic",
        "models": ["claude-sonnet-5"],
        "api_key": null,
        "api_key_saved": true,
        "base_url": ""
      }
    }
  },
  "options": {
    "provider_types": ["anthropic", "openai", "..."],
    "permission_levels": ["readonly", "safe", "standard", "yolo"],
    "permission_modes": ["ask", "deny"]
  },
  "env": {"ANTHROPIC_API_KEY": true, "OPENAI_API_KEY": false, "TAVILY_API_KEY": true, "EXA_API_KEY": false},
  "provider_type_env_vars": {"anthropic": ["ANTHROPIC_API_KEY"]},
  "provider_type_default_models": {"anthropic": ["claude-sonnet-5"]}
}
```

- `config.providers.<name>.api_key` is `"${VAR}"` for env references and `null` for both literal secrets and unset values
- `config.providers.<name>.api_key_saved` is `true` only when a literal secret is stored on disk; the secret value itself is never echoed
- `config.web.tavily.api_key` and `config.web.exa.api_key` use the same masking rules; each provider key is shared by its fetch and search implementation
- `env` reports whether each referenced env var is currently set (built-in env names per provider type plus any `${VAR}` referenced in the config)
- `provider_type_env_vars` — provider type → API key env var names
- `provider_type_default_models` — provider type → default model ids
- `models` is normalised to a list of model ids; per-model metadata overrides come back under `model_overrides` if present
- `config.mcp` is never returned: its `env` and `headers` can hold secrets, and the editor does not change it

### `PUT /api/settings`

Replace the global config file. Validates input and writes atomically.

```json
{
  "config": {
    "permission": {"level": "safe", "mode": "ask"},
    "web": {
      "fetch": "local",
      "search": "off",
      "tavily": {"api_key": null}
    },
    "providers": {
      "anthropic": {
        "type": "anthropic",
        "models": ["claude-sonnet-5"],
        "api_key": "sk-...",
        "base_url": ""
      }
    }
  }
}
```

Provider API keys and `web.tavily` / `web.exa` keys have three states:

- `null` (or omitted) — keep the existing value on disk; required when the UI never sees the literal secret
- `""` — clear the field; runtime falls back to the provider type's env discovery
- non-empty string — write verbatim. `${VAR}` syntax is preserved; anything else is stored as a literal secret

`mcp` in the request is ignored; the saved file keeps the `mcp` it had.

Returns the same shape as `GET /api/settings` reflecting the freshly-saved file. Returns `400` with `{"detail": "..."}` for unsupported provider types, out-of-range compact threshold, etc.

## Sessions

All session endpoints are in `cli/src/mycode_cli/server/routers/sessions.py`.

### `GET /api/sessions?cwd=...`

List sessions. Optional `cwd` filters by workspace. Each session includes `is_running` boolean.

Response: `{sessions: [...]}`

### `GET /api/sessions/search?q=...&cwd=...&limit=...`

Search sessions by title and visible conversation text. `q` is required and non-empty (`422` otherwise); `cwd` filters by workspace like the list endpoint; `limit` (default `50`, minimum `1`) caps the number of results.

Response:

```json
{
  "results": [
    {
      "session": {"id": "...", "cwd": "...", "title": "...", "created_at": "...", "updated_at": "...", "is_running": false},
      "snippet": {"before": "text before the match", "match": "Matched Text", "after": "text after the match"}
    }
  ]
}
```

Matching rules:

- Case-insensitive substring match of `q` against the session title and the visible text of `user` and `assistant` messages. Thinking blocks, tool results, attachment payloads, skill snapshots, and rewound turns are not searched.
- Runs of whitespace (including newlines) in both `q` and message text collapse to a single space before matching; a whitespace-only `q` returns `{results: []}`.
- `snippet` comes from the first body match in timeline order: up to 60 characters before and 80 after, with `match` in its original casing. No ellipses are added. `snippet` is `null` when only the title matched.
- Results are ordered by `updated_at` descending, like the list endpoint.

### `POST /api/sessions`

Create a new session.

Request body (`SessionCreateRequest`):

```json
{
  "cwd": null
}
```

`cwd` defaults to the server's current working directory. A new uuid-hex `session_id` is allocated.

Response: `{session: {...}, messages: []}`

Missing directories return `400` with `{"detail": "Working directory does not exist: ..."}`.

### `GET /api/sessions/{id}`

Load session with full message history. If the session has an active run, overlays in-memory state:

```json
{
  "session": {...},
  "messages": [...],
  "session_usage": {"input_tokens": 1000000, "cache_read_tokens": 860000, "output_tokens": 40000, "total_tokens": 1040000},
  "session_cost": {"input": 0.08, "cache_read": 0.05, "output": 0.26, "total": 0.39},
  "active_run": {...} | null,
  "pending_events": [...],
  "pending": {"steers": [...], "queue": [...]},
  "jobs": [{"id": "<job id>", "tool_use_id": "toolu_x", "name": "bash", "label": "pytest -q", "started_at": "...", "pid": 12345}]
}
```

For an active chat run, `messages` ends with the run's last committed user message: the input, a `tool_result` message, or a delivered steer or queued message once its `user_message` event is buffered. `pending_events` holds the buffered SSE events after that point, which rebuild the rest of the turn exactly as the live stream did. The web UI reapplies them, then reconnects with `after=<last seq>`, or `after=<active_run.last_seq>` when nothing is pending.

`pending` lists the active run's undelivered steers and queued messages, each a user message carrying `meta.input_id`, with document data redacted as in `messages`. Queued messages whose turn has started but is not yet announced by `user_message` are still listed, so a reconnect during that turn's first request shows them; the event then removes them. Background job notifications waiting as steers or queue items are not listed: they are not user input and the client never restores them. Idle sessions return empty lists.

`jobs` lists the background jobs (commands and agents) still running in the session, idle or not, as `BackgroundJobInfo` (`GET /api/events`): `label` is the shortened command or the agent's description, `started_at` an ISO timestamp. `GET /api/events` keeps the list current.

For idle sessions, `messages`, `session_usage`, and `session_cost` come from one raw timeline read plus the subagent timelines. The totals sum every billed request — tool loops, compaction, rewound turns, and every subagent turn (`docs/sessions.md`) — with the same rules as turn totals: missing token fields and unpriced records are skipped, and any total-only cost reduces `session_cost` to `{"total": ...}`. `null` means nothing is known.

For active runs, history, pending events, and current totals come from one in-memory snapshot. The totals survive usage-event eviction and are updated by subsequent SSE usage events. A blocking `agent` call adds its child's `usage` and `cost` to these totals once its `tool_done` is buffered; a background child's spend appears at the next idle load. Loading is serialized with run starts and delete.

Assistant and compact messages return their persisted per-request `meta.usage` and `meta.cost` unchanged.

`active_run.kind` distinguishes chat and compact runs. While a compact run is active, `messages` is the pre-run history with no optimistic turn appended; the web UI uses `kind` to restore its `Compacting…` state after a refresh.

### `DELETE /api/sessions/{id}`

Delete session. Returns `409` if session has a running task, or if another process has it open or holds one of its subagents' locks (`{"detail": {"message": "..."}}`). Kills the session's background jobs first.

### `DELETE /api/sessions/{id}/jobs/{job_id}`

Kill one running background job: a command, or a background agent's turn. Its result is still delivered to the model like any other completion and says the user stopped it, with the signal's exit code or `status: "cancelled"`, and `job_finished` follows. Returns `404` when the session has no such running job; `job_id` is validated like `child_id`.

### `GET /api/sessions/{id}/agents/{child_id}`

Load a subagent session (`docs/sessions.md`, Subagent sessions) in the shape of `GET /api/sessions/{id}`:

```json
{
  "session": {"id": "<child id>", "description": "...", "provider": "...", "model": "...", "effort": "...", "permission": "...", "created_at": "...", "last": {...}},
  "messages": [...],
  "session_usage": {...},
  "session_cost": {...},
  "active_run": {...} | null,
  "pending_events": [...],
  "pending": {"steers": [], "queue": []},
  "jobs": []
}
```

- `session` is the child's `agent.json` plus its `id`; `last` is absent while a turn runs and after a crash, and `effort` when the provider decides it
- The totals are the child's own timeline
- With a running turn, `active_run` is its `kind: "agent"` run and the active-run rules of the parent route apply
- `child_id` must match `^[A-Za-z0-9_-]{1,128}$` (`422` otherwise); `404` when the child or its `agent.json` does not exist
- A child's run can start after its call names it, so a client that opens the child first attaches on `run_started` for `<id>/<child_id>`

### `GET /api/sessions/{id}/logs/{job_id}?after=0`

Stream the log of a background command, `bash-<job_id>.log` in the session's `tool-output/` (`docs/tools.md`, bash), as `text/plain`, starting at byte `after` (`>= 0`). While the job runs in the session, the response follows the file; once the job is gone and the file is read to its end, or at once when the job is not running, it ends. A client that loses the connection reconnects with `after` set to the bytes it has. `404` when the log does not exist. `job_id` is validated like `child_id`.

## Workspaces

All workspace endpoints are in `cli/src/mycode_cli/server/routers/workspaces.py`.

### `GET /api/workspaces/roots`

List allowed workspace roots. Roots are read from `MYCODE_WORKSPACE_ROOTS` or `WORKSPACE_ROOTS` env vars (comma-separated paths). Defaults to `$HOME` and `/`.

Response: `{roots: [...]}`

### `GET /api/workspaces/browse?root=...&path=...`

Browse directories within a root. Returns subdirs only, no dotfiles.

Response:

```json
{
  "root": "/Users/example",
  "path": "projects",
  "current": "/Users/example/projects",
  "entries": [{"name": "mycode", "path": "projects/mycode"}],
  "error": ""
}
```

### `GET /api/workspaces/cwd`

Returns current working directory of the server process.

Response: `{cwd: "...", exists: true}`

### `GET /api/workspaces/files?cwd=...&dir=...&prefix=...`

List files and directories under `cwd/dir` for `@` attachment completion. Directories first, then files, both sorted case-insensitively by name. Dotfiles are included. Entries are filtered by `prefix` on the server, then capped at 100 with a `truncated` flag. `kind` is a coarse attachment classification (`directory`, `image`, `document`, `text`) by magic bytes / extension.

Response:

```json
{
  "entries": [
    {"name": "components", "path": "src/components/", "kind": "directory"},
    {"name": "config.ts", "path": "src/config.ts", "kind": "text"}
  ],
  "truncated": false,
  "error": ""
}
```

`error` is non-empty (and `entries` empty) when `cwd` does not exist, `dir` resolves outside `cwd`, or the target is not a directory.

## SSE Contract

`GET /api/runs/{run_id}/stream` produces the following event types. The `StreamEvent` schema is in `cli/src/mycode_cli/server/schemas.py`.

**Do not change event names or payload shapes without updating server, CLI, and web UI.**

| event                 | payload fields                                                                                                                      |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `reasoning`           | `delta: str`                                                                                                                        |
| `reasoning_done`      | `duration_ms: int`                                                                                                                  |
| `text`                | `delta: str`                                                                                                                        |
| `tool_start`          | `tool_call: {id, name, input}`, `parent_tool_use_id?: str`                                                                          |
| `tool_output`         | `tool_use_id: str`, `output: str`, `metadata?: dict`, `parent_tool_use_id?: str`                                                    |
| `tool_done`           | `tool_use_id: str`, `output: str`, `is_error: bool`, `metadata?`, `parent_tool_use_id?: str`                                        |
| `compact`             | `trigger: "auto" \| "manual"`                                                                                                       |
| `user_message`        | `message: {role, content, meta}`                                                                                                    |
| `error`               | `message: str`                                                                                                                      |
| `cancelled`           | _empty payload_                                                                                                                     |
| `permission_request`  | `request_id: str`, `tool_use_id: str`, `tool_name: str`, `preview: str`, `agent?: str`, `script?: str`                              |
| `permission_resolved` | `request_id: str`, `decision: "allow" \| "deny"`                                                                                    |
| `usage`               | `context_tokens?`, `context_window?`, `model?`, `turn_usage?`, `turn_cost?`, `turn_duration_ms?`, `session_usage?`, `session_cost?` |

Parallel-safe tool calls run concurrently (`docs/sdk.md`, Parallel calls). Their `tool_start` events come in call order and their later events interleave, so clients match `tool_output` and `tool_done` by `tool_use_id`. Each agent's permission requests come one at a time; parallel blocking subagents can each have one pending, so clients keep a list.

A tool event with `parent_tool_use_id` belongs to a nested call: a call made by the tool call with that id, which in code mode is a `python` call (`docs/sdk.md`, Nested calls). Its id is `<parent id>/<n>`. Nested calls of one parent can run concurrently, so their events interleave. They are not part of the session history: a client showing a loaded session reads them from the `python` result's `metadata` (`docs/tools.md`, Code mode).

`tool_output` is ordered, append-only display text. Clients do not insert separators between events. Under buffer pressure, `[live output omitted]` replaces one continuous middle segment. `tool_done.output` is the authoritative final result. Once a tool's `tool_done` is buffered, the server may drop that tool's earlier `tool_output` events — a consumer that has not read them yet skips straight to the `tool_done`. A `tool_output` with `metadata` replaces the call's metadata so far (`docs/sdk.md`, Tools); its `output` may be empty. An `agent` call sends one as soon as its child exists, naming it in `metadata.session_id`.

`tool_done` sends the display result only. The SDK event's multimodal `content`, such as an image a tool read, is not sent; it stays in the persisted `tool_result` block for provider replay.

`compact.trigger` matches the persisted marker's `meta.trigger`: `auto` inside a chat run, where the marker belongs to the running turn, and `manual` for a compact run.

`user_message` carries a user message delivered inside the run after it was committed: merged steers (`meta.steer: true`) or the merged queue that starts the next turn. `meta.input_ids` lists the `input_id` of each delivered item, so clients can drop them from their pending lists. It also starts a new usage segment: the server advances the session base to the current session totals, and later `usage` events add only the new segment's `turn_usage` and `turn_cost`.

`cancelled` ends a user-stopped chat or compact run after cleanup. A cancelled in-flight tool emits `tool_done` with `is_error: true` and its cleanup output before `cancelled`.

`permission_request` and `permission_resolved` bracket a wait inside the agent's `before_tool` hook. Clients respond via `POST /api/runs/{run_id}/decide`; `permission_resolved` lets reconnecting or second-tab clients dismiss the prompt. A blocking subagent's request arrives on the parent's run with `agent` set to the subagent's description and `tool_use_id` naming the child's call. A nested call's request has `script` set to the description of the `python` call whose code made it, and `tool_use_id` naming the nested call.

An agent run's stream carries the child turn's events with the same contract; its `usage.session_*` values are the child session's totals.

The server adds `model`, `context_window`, `session_usage`, and `session_cost` to the SDK usage event described in docs/sdk.md. `context_tokens` is the latest normal request's context usage; `turn_usage`, `turn_cost`, and `turn_duration_ms` are cumulative snapshots for the turn. `session_usage` and `session_cost` add the current turn totals to the pre-run session totals. All costs are USD. SSE omits `None` fields; absence means the current snapshot is unavailable and clients must clear any previous value.

Every event also carries `seq: int` for reconnect support. The web UI uses `after` to resume after a sequence number. The reconnect cache is bounded by event count and tool-output bytes; if older events were evicted, the first returned `seq` is greater than `after + 1`. The server does not synthesize or rewrite events to represent that gap. A session snapshot is unaffected by evictions before its history boundary, since the history covers those events; only the current step's events can be missing.

## Run Manager

`cli/src/mycode_cli/server/run_manager.py` manages concurrent runs:

- One active run per session, regardless of kind: routes check under `session_operation(session_id)`, which every run start holds, and answer `409`; `ActiveRunError` guards the invariant inside the manager
- `session_operation` covers this process only. Across processes, each run holds the session lock (`docs/sessions.md`, Session Lock) from before its first disk write until it frees the session's active slot; a refused claim answers `409`
- Three run kinds share the lifecycle: `start_run(kind="chat" | "agent")` iterates `agent.achat(user_message)`; `start_compact()` awaits `agent.acompact()` and emits one `compact` event with `trigger: "manual"` after the marker is persisted
- Compact runs carry no `user_message`; snapshots return `base_messages` unchanged
- Agent runs are subagent turns started by `ServerAgentHost`, the server's subagent host, built with the parent agent for each chat, wake and compact run. An agent run is keyed `<parent id>/<child id>`, holds no session lock (the `agent` tool holds the child's), and has no queue or job registry; its `session_base` is the child's totals
- The `agent` tool follows its run through `RunState.tap`, which receives every event the run buffers, nested tool events included. The run writes the turn's outcome to `agent.json` before `run_finished`. A run that cannot start ends the turn as `failed` with the error
- A blocking `agent` call's `tool_done` adds the child's `usage` and `cost` to the run's totals
- `RunState` tracks a bounded reconnect event buffer and condition variable for streaming
- Explicit permission `deny` marks the run as cancelled and calls `agent.cancel()`
- A user stop ends the run with a `cancelled` event and `status: "cancelled"`; `error` stays unset. Persist or cleanup exceptions still fail the run even if cancel was already requested
- `cancel_run()` requests cancellation once and waits for completion; repeated requests and HTTP disconnection do not interrupt cleanup
- `aclose()` cancels unfinished runs, awaits their cleanup, and releases cached state, then closes the MCP connections
- Finished runs pruned after 300 seconds (`FINISHED_RUN_TTL_SECONDS`)
- `snapshot_session()` returns reconnect data for active runs: the history through the run's last committed user message, the buffered events after it, pending steers and queue, and current cost. The run records its commits through `achat(on_persist=...)`; a steer or queued message joins the history at its `user_message` event, the point clients start its segment from
- A chat run keeps a queue of messages. When `achat()` completes normally, the run takes the queue; if it is not empty and no stop was requested, it merges the items, records the merged turn in the catalog, and calls `achat()` again on the same agent, until the queue is empty. A stop that lands while the turn is recorded ends the run before that call
- `user_message` for the merged message is emitted at the first event of that call, since `achat()` commits its user message before yielding anything; a failed commit surfaces as `error` with no `user_message`
- The final take and leaving the session's active slot happen together, so no enqueue is accepted and then dropped
- A cancelled or failed run drops its queue; the SDK discards pending steers. The client still holds those items and restores them
- `jobs_for(session_id)` returns the session's `BackgroundJobs` registry (`cli/src/mycode_cli/background.py`), which holds its background commands and agents. It outlives runs: the agent is rebuilt per request, the registry is not. A finished background job appends its notification block to the registry and calls the deliver callback the last `POST /api/chat` installed. Under the session operation, the callback steers the block into an active chat run, queues it when the run refuses steers, starts a wake run (`RunState.wake`) when the session is idle and not suspended, and does nothing during a compact run or while a chat run is closing. The results are taken right before the run starts; a wake whose preparation fails, including a session another process has open, sets `suspended` and leaves nothing in flight
- A run frees the session's active slot and reconciles the registry in the same step (`_release_session`), at the chat loop's final take or when the run finishes, because a free slot lets a wake start and take the pending results. The reconcile checks `agent.messages`, the committed records: blocks found there are dropped, the rest return to pending. A cancelled run, or a wake run that committed nothing, sets `suspended`, which holds wakes until the next `POST /api/chat`; a result that arrived during a wake and missed it is not a reason to suspend. Once the run has finished, anything still pending is offered again through `deliver_pending`, which logs a failing callback and keeps the blocks, so a completion during a compact run is delivered when the compact ends
- Every run's start and end is published to `GET /api/events` subscribers as `run_started` and `run_finished`; the registry's `on_change` publishes `job_started` and `job_finished` the same way
- `live_jobs(session_id)` describes the running jobs for the session snapshot; `has_job(session_id, job_id)` tells the log route whether to follow; `kill_job(session_id, job_id)` kills one and leaves its drain task to deliver the result
- `close_jobs(session_id)` kills the session's background jobs; `aclose()` suspends every registry, cancels the runs, then closes every registry
