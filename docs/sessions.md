# Sessions

Sources: `mycode/src/mycode/session.py`, `cli/src/mycode_cli/sessions.py`

## Storage Layout

```text
<data_dir>/
  <session_id>/
    meta.json      # CLI-owned catalog entry
    messages.jsonl # SDK-owned append-only timeline
    tool-output/   # CLI tool spill files, created lazily
    lock           # CLI flock(2) target; holds the claiming process's name and pid
    agents/        # CLI subagent sessions, created with the first one
      <child_id>/  # messages.jsonl, agent.json, tool-output/, lock; no meta.json
```

The SDK owns only `messages.jsonl` and does not know about workspaces, titles, catalog timestamps, or tool output. Applications may keep their own files beside the timeline. The CLI adds `meta.json`, `tool-output/`, `lock`, and `agents/` and resolves `data_dir` to `$MYCODE_HOME/sessions/` (default `~/.mycode/sessions/`).

The SDK timeline appears on the first persisted message. The CLI normally creates its catalog entry on the first user turn; the explicit `POST /api/sessions` endpoint creates an empty `"New chat"` entry immediately.

## Session Lock

One process writes a session at a time. An `Agent` keeps its loaded history in memory, so two writers would interleave records and append rewind markers that refer to different histories. The SDK takes no lock; the CLI makes every writer claim the session with `SessionStore.lock(session_id, holder)`, an exclusive `flock(2)` on `<session_dir>/lock`:

- The TUI holds the claim while the session is open, from before its history loads until `/new`, `/resume`, or exit.
- `mycode run` holds it for the whole process.
- The web server holds it for each run (chat, compact, wake) from before the run's first write until the run frees the session, and while deleting a session. It rebuilds the agent from disk for every run, so it holds nothing between runs.
- A subagent turn holds its child session's own lock instead (Subagent sessions), since a background child keeps writing after the parent's run ends.

A refused claim raises `SessionLockedError` naming the holder, e.g. `session <id> is in use by the terminal UI (pid 4242)`; the CLI reports it and the server answers `409`. Readers take no claim. The kernel drops the lock when its process exits, so a crash leaves no stale claim.

A session left with only its lock file, never written or deleted, is removed when its claim is released. The removal deletes the lock file last among the session's files and while still holding it, and a claim checks that it locked the file the path still names, so no two processes ever hold the same session.

Known limitation: when server shutdown cancels a request that is still preparing a run, the request releases its claim at once, while a disk write it already started may still finish.

POSIX only.

## Subagent sessions

Each child of the `agent` tool (`docs/subagents.md`) is a session in the parent's `agents/` directory, the `data_dir` of the children's `SessionStore`. The parent's history links an `agent` call to its child through the result's `metadata.session_id`. A child has no `meta.json`, so the catalog does not list it, and deleting the parent deletes its children.

`agent.json` is written before each turn and replaced whole on every change:

```json
{
  "description": "Find the config loader",
  "provider": "anthropic",
  "model": "claude-sonnet-5",
  "effort": "high",
  "permission": "safe",
  "created_at": "...",
  "last": {"status": "completed", "tool_calls": 12, "duration_ms": 45210, "usage": {...}, "cost": {...}, "finished_at": "..."}
}
```

`description` and `created_at` are fixed when the child is created. `provider` (the configured provider name), `model`, `effort` (`null` for the provider's default) and `permission` are the settings of the latest turn, which a resume keeps unless its call gives new ones (`docs/subagents.md`, Child). `last` is the latest finished turn's outcome, in the fields of the result metadata (`docs/subagents.md`), plus `finished_at`. Each turn writes the file without `last` when it starts and writes `last` when it ends, so a child with no running turn and no `last` was interrupted. An `agent.json` that lacks one of the string fields (all but `effort`), or whose `last` lacks `status` or `finished_at`, counts as missing: the child cannot be resumed and the UIs do not show it.

A child turn holds the child's own lock, with holder `a subagent turn`, from before it touches the child's files until it has written `last`.

## meta.json

```json
{
  "cwd": "/path/to/workspace",
  "title": "...",
  "created_at": "...",
  "updated_at": "..."
}
```

- `cwd` — CLI workspace, used for session filtering and restoration; stored and compared with `~` and symlinks resolved (`config.resolve_cwd`), so the TUI and web agree on a workspace reached through a symlink
- `title` — first readable user text, flattened and truncated to 48 characters; `"New chat"` until then
- `created_at` / `updated_at` — CLI catalog timestamps

`updated_at` tracks user-visible session changes: a user turn, rewind, or successful manual compact. Provider/tool messages within a turn do not update the catalog separately.

The CLI lists sessions by scanning valid `meta.json` files, optionally filters by `cwd`, and sorts by `updated_at` descending. Per-turn provider/model state remains on each `ConversationMessage.meta`.

## messages.jsonl Record Types

Each line is a JSON object. The `role` field acts as a discriminator.

### Regular message

Standard `user` or `assistant` message in the internal block format.

```json
{"role": "user", "content": [{"type": "text", "text": "..."}], "meta": {"created_at": "..."}}
{"role": "assistant", "content": [{"type": "thinking", "text": "...", "meta": {"duration_ms": 1200}}, {"type": "text", "text": "..."}, {"type": "tool_use", "id": "...", "name": "...", "input": {...}}], "meta": {"created_at": "...", "provider": "...", "model": "...", "stop_reason": "...", "usage": {"total_tokens": 1456, "input_tokens": 1400, "cache_read_tokens": 1200, "cache_write_tokens": 100, "output_tokens": 56, "reasoning_tokens": 20}, "cost": {"input": 0.0001, "cache_read": 0.0002, "cache_write": 0.0001, "output": 0.0008, "reasoning": 0.0003, "total": 0.0015}, "context_window": 200000}}
```

`assistant.meta.stop_reason` uses the canonical values `stop`, `tool_use`, `length`, `error`, `cancelled`, and `unknown`. Provider adapters convert their native finish reasons before persistence. A record with `stop_reason="error"` also stores the `error` event's message in `assistant.meta.error`. `assistant.meta.model` records the selected request model, not a provider-returned alias or routed model name. A streamed tool block with unparseable JSON carries `meta.invalid_input=true` plus the original text in `meta.raw_arguments` and the parser message in `meta.parse_error`.

`tool_result.content` may store `text` and `image` blocks.

A user message delivered mid-turn by `Agent.steer()` carries `meta.steer=true` and `meta.input_ids`, the `meta.input_id` of each merged item in order, skipping items without one. It holds every merged item's content blocks in order:

```json
{"role": "user", "content": [{"type": "text", "text": "use sqlite"}, {"type": "text", "text": "and keep the tests"}], "meta": {"created_at": "...", "steer": true, "input_ids": ["c1", "c2"]}}
```

Tool results followed by a `meta.steer` user message mean the turn continued with the steer, not that it was stopped between rounds. Without a following steer, tool results as the last record of a turn mean it ended before its next request.

`meta.created_at` (ISO-8601 UTC) records when the runtime committed the message, before `on_persist` and the store append. Every committed record carries it — user input, assistant responses, `tool_result` messages, and `compact` / `rewind` markers — with or without a configured store. A caller-supplied value is kept. Lines written before the field existed have none and are never backfilled.

Turn timing is derived from `meta.created_at`. A turn starts at a user message that is not `tool_result`-only and continues until the next such message; a steer message therefore starts a new segment with its own usage and duration. Automatic compact markers belong to that turn; manual and untagged markers stand alone. Each `usage.turn_duration_ms` measures from the opening user record to the assistant or automatic compact record the event follows; a segment closed by a steer runs to the steer message's `meta.created_at`. Reloading those same records gives the same value; calculation rules are in docs/sdk.md.

Interrupted turns may append partial assistant or tool-result records after the last `usage` event, so the last record's timestamp can exceed the streamed endpoint. `assistant.meta.stop_reason` describes one provider response, not the whole turn's outcome. Timestamp differences are wall-clock estimates, not runtime measurements of turn completion.

Each matching `/<skill-name>` token prepends a text block with `meta.skill_snapshot=true` before the original user text. The snapshot contains the frontmatter-free `SKILL.md` body, source path, and base directory. The session persists it for provider replay. Session titles and TUI/Web history use the original text.

Snapshots stay in the session timeline across compaction, but a snapshot before the last `compact` marker and outside its tail reaches providers only through the summary; its `location` lets the model re-read the skill file.

A background job notification (`docs/tools.md`) is a text block with `meta.job`:

```json
{"type": "text", "text": "Background bash finished (pid 12345, exit code 1): pytest -q\nLog: …\n\n…", "meta": {"job": {"id": "<job id>", "tool_use_id": "toolu_x", "name": "bash", "label": "pytest -q", "exit_code": 1}}}
{"type": "text", "text": "Agent finished: Find the config loader\n\n…", "meta": {"job": {"id": "<job id>", "tool_use_id": "toolu_y", "name": "agent", "label": "Find the config loader", "session_id": "<child id>", "status": "completed", "tool_calls": 12, "duration_ms": 45210, "usage": {...}, "cost": {...}}}}
```

`id` is the job's generated id. `tool_use_id` names the `tool_use` block that started the job and `name` its tool. For `bash`, `label` is the shortened command and `exit_code` the process return code. For `agent`, `label` is the description, `session_id` the child, and the rest is the turn's outcome as in the result metadata. Job blocks appear in three `user` message shapes: a wake message holding only job blocks (no `meta.steer`, no `meta.input_ids`), a steer message mixing job blocks with the user's steer items (`meta.input_ids` lists the user items only), or at the front of a normal user turn. Providers replay them as plain text. The CLI's `display_text` skips them, as it skips attachments and skill snapshots, so titles, history echoes, and queue previews never show command output; a wake message is therefore not a rewind target.

`assistant.meta.usage` holds canonical facts for one provider request. A missing key means the provider did not report it.

| field                | semantics                                                              |
| -------------------- | ---------------------------------------------------------------------- |
| `total_tokens`       | upstream official total, else `input_tokens + output_tokens`           |
| `input_tokens`       | full effective input, **including** cache reads and writes             |
| `cache_read_tokens`  | subset of `input_tokens`                                               |
| `cache_write_tokens` | subset of `input_tokens`                                               |
| `output_tokens`      | full output, **including** reasoning                                   |
| `reasoning_tokens`   | subset of `output_tokens`                                              |

`usage.total_tokens` is the request's context metric. Compaction and context displays compare it with `context_window`.

`assistant.meta.cost` is the fixed USD cost recorded when the request completes. SDK estimates contain `input`, `output`, optional cache/reasoning components, and `total`. Provider-reported totals contain only `total`. Missing cost means the request could not be priced.

`assistant.meta.context_window` is the effective model context window for the request.

Failed or cancelled streams may persist partial assistant content with `stop_reason="error"` or `"cancelled"` and no `usage` because final usage never arrived.

Adapter normalization (canonical ← raw; missing fields stay unknown unless noted in docs/providers.md):

| provider        | input                                              | cache read / write                                            | output                                          | reasoning                                    |
| --------------- | -------------------------------------------------- | ------------------------------------------------------------- | ----------------------------------------------- | -------------------------------------------- |
| `anthropic*`    | `input_tokens + cache_creation_* + cache_read_*`   | `cache_read_input_tokens` / `cache_creation_input_tokens`     | `output_tokens`                                 | `output_tokens_details.thinking_tokens`      |
| `openai`, `xai` | `input_tokens`                                     | `input_tokens_details.cached_tokens` / `.cache_write_tokens`  | `output_tokens`                                 | `output_tokens_details.reasoning_tokens`     |
| `openai_chat*`  | `prompt_tokens`                                    | `prompt_tokens_details.cached_tokens` / `.cache_write_tokens` | `completion_tokens`                             | `completion_tokens_details.reasoning_tokens` |
| `google`        | `prompt_token_count + tool_use_prompt_token_count` | `cached_content_token_count` / not reported                   | `candidates_token_count + thoughts_token_count` | `thoughts_token_count`                       |

### Compact event

```json
{"role": "compact", "content": [{"type": "text", "text": "<summary>"}], "meta": {"created_at": "...", "trigger": "auto", "provider": "...", "model": "...", "usage": {...}, "keep_from": 12}}
```

The marker stores the summary and its request usage. Automatic compaction also includes that request in the turn's cumulative usage. `meta.keep_from` is the visible-history index of the first message kept verbatim after the summary. See "Context Compaction" below.

`meta.trigger` is `auto` when the agent loop wrote the marker inside a turn and `manual` when an `acompact()` call wrote it. The two land in the same positions, so ownership reads the field rather than the position: an automatic marker belongs to its turn, a manual one stands alone. Markers written before the field existed have neither and stand alone.

### Rewind event

```json
{"role": "rewind", "meta": {"rewind_to": 5, "created_at": "..."}}
```

Marks an undo point. See "Rewind" below.

## Load Order

When the SDK's `SessionStore.load_messages` runs:

1. Read all JSONL lines into a raw list
2. `apply_rewind()` — scan sequentially; when a rewind record is found, truncate the accumulated list to `meta.rewind_to` and continue

`load_messages` returns the timeline minus rewound tails as visible history. `compact` records stay in place as inline markers — UIs render them as dividers, and the agent substitutes the summary into provider context on each request (see "Provider projection"). Orphan `tool_use` blocks left by an interrupted run are closed by the provider adapter when messages are replayed, not by the loader.

## Context Compaction

The agent checks before every provider request of a turn, ahead of steer delivery. The rules are pure functions in `mycode/src/mycode/compact.py`.

1. `should_compact()` — estimate the context the request will send: the `usage.total_tokens` of the last valid assistant message after the latest compact marker, plus about one token per four characters of the messages after it. Compact when the estimate ≥ `context_window × compact_threshold` (default `0.8`). When no message after the latest marker reported usage, there is no check.
2. `find_keep_from()` — choose the tail: the newest step after the latest marker, whatever its size, plus the earlier steps that fit `min(20_000, context_window // 10)` estimated tokens. A step starts at an assistant message or a user message without tool results, so the tail never starts with tool results. When every message after the marker fits, only the newest step is kept, so the rest is summarized.
3. Send the summary request: the normal request with its messages cut where the tail starts, plus one `user` message carrying the summary prompt. The system prompt, tools and settings are those of a normal request, so providers reuse the cached prefix. Only the text of the response is used.
4. Persist a compact marker with the summary, `meta.trigger="auto"`, the request's usage and cost, and `meta.keep_from`. The original messages remain in JSONL and visible history.
5. Emit the `compact` stream event with `{"trigger": "auto"}`, then a `usage` event.

The summary covers the messages before the tail, and the tail follows it verbatim, so the two do not overlap. The marker is written before the request it makes room for and before any steer delivered at that step.

The headroom `(1 - compact_threshold) × context_window` is the room left for a response once a check passes, and each request's output limit is lowered to the room its context leaves (`docs/providers.md`, Output Token Cap). The summary request needs no extra room: it leaves out the tail and adds only the summary prompt.

When the summary request fails or returns an empty or incomplete summary, nothing is persisted. The agent logs a warning, continues the turn with the full history, and skips automatic compaction for the rest of that turn. Marker persistence failures propagate. User stop ends the turn with `cancelled` after cleanup; a marker commit already in progress finishes and is not rolled back.

### Manual compaction

`Agent.acompact()` / `Agent.compact()` run steps 2 to 4 on demand, ignoring the threshold and recording `meta.trigger="manual"`. They return the committed marker. They raise `NothingToCompactError` before any provider request when `has_compactable_history()` is false: no step follows the latest marker, or no message that the latest summary leaves uncovered precedes the newest step. An empty or incomplete summary raises `ValueError`. See docs/sdk.md for the public API and the CLI's `/compact` command.

### Provider projection

Visible state preserves pre-compact history and `compact` markers. When the agent builds a provider request, `compact.project()` rebuilds a provider-facing view from the latest `compact` marker:

- one synthetic `user` message that frames the continuation, embeds the summary text, and points at the original JSONL transcript; it carries the marker's `meta.created_at`
- the marker's tail, `messages[keep_from:marker]`
- the messages after the marker

Everything else before the marker, including earlier markers and their tails, is left out. The tail holds at least one step, and its first message decides the head's shape:

- an `assistant` message → no ack; the summary `user` message ends with a resume instruction so the LLM continues directly
- a `user` message → a short synthetic `assistant` ack (`Acknowledged.`) is inserted after the summary to preserve user/assistant alternation

Provider adapters receive this view as `ProviderRequest.messages`. The visible list seen by UIs and used by rewind never contains these synthetic substitutes.

### Current date notices

With `Agent(include_current_date=True)`, the agent adds the local date to the projected view. It walks the view's `user` messages that have no tool results and carry `meta.created_at`, and converts each stamp to a local date. The first such message gets the text block `<current_date>YYYY-MM-DD</current_date>` ahead of its content, and so does each later one whose date is later than the last notice.

Tool results carry no notice. Text in their message would reach the OpenAI adapters ahead of the results, and a separate message after them would start a new user turn inside the tool loop. A turn that runs past midnight therefore learns the new date from its next user input, steer, background job result or compaction.

The summary message of a compaction carries its marker's `meta.created_at`, so it starts with the date of the compaction. The tail that follows it was committed earlier, which is why only a later date adds a notice.

The notices are a function of the committed stamps, so a later request repeats the earlier ones in the same place and the provider's cached prefix stays valid. A summary request gets the notices of its own cut history, which match the normal request up to the cut.

## Rewind

Triggered by `POST /api/chat` with `rewind_to`:

1. Server validates the target is a real user message (a merged steer message counts as one)
2. Server calls `append_rewind(session_id, rewind_to)` — appends a rewind marker to JSONL
3. Agent auto-resumes; `apply_rewind()` produces the truncated visible history

Rewind indices refer to the visible history, which now includes pre-compact turns and inline `compact` markers. Rewinding to a real user message before a `compact` marker slices the marker away along with the rest of the tail — the next provider request will then see the full pre-compact history again. The marker itself is never a valid rewind target. A marker's `keep_from` points before the marker, so a rewind either removes the marker or leaves its tail intact.

## tool-output/ Logs

The CLI creates `CliDeps(cwd, tool_output_dir, web, jobs, agents)` for each agent, with `tool_output_dir` from `SessionStore.tool_output_dir(session_id)`, and passes it through `Agent(deps=...)`. Bash writes output exceeding its 2000-line or 50KB display limit as raw combined stdout/stderr to `<tool_output_dir>/bash-<tool_call_id>.log`; webfetch uses the same directory for truncated converted content. Tool results cite the saved path. The web server saves an upload the message does not hold whole as `<tool_output_dir>/upload-<id>`, and the attachment cites it (`docs/tools.md`, Attachments).

The CLI sets `tool_output_dir` to `<data_dir>/<session_id>/tool-output/`. It is created only when something spills. The SDK has no output-directory policy.

Cancelled bash calls persist the captured final tail plus `error: cancelled`; truncated results also cite the raw log. Live `tool_output` events are not session data.

## Store APIs

SDK `SessionStore` (`mycode/src/mycode/session.py`) manages only the timeline:

- `SessionStore(data_dir: Path)` — required; no default
- `session_exists(session_id)` — check whether `messages.jsonl` exists
- `load_messages(session_id)` — visible history after applying rewind markers
- `load_raw_messages(session_id)` — raw append-only JSONL, including rewound tails and markers; returns `[]` when absent
- `append_message(session_id, message)` — append one line, creating the session directory lazily
- `append_rewind(session_id, rewind_to)` — append a rewind marker

CLI `SessionStore` (`cli/src/mycode_cli/sessions.py`) extends the SDK store with catalog and application lifecycle operations. A catalog entry is a `SessionInfo` (`id`, `cwd`, `title`, `created_at`, `updated_at`); a missing or unreadable `meta.json` means the session has no entry:

- `create_session(session_id, *, cwd)` — create a `"New chat"` catalog entry without creating a timeline
- `record_user_turn(session_id, *, cwd, text)` — lazily create metadata, derive the first title, and update activity time
- `touch(session_id)` — update activity time after rewind or successful manual compact
- `load_metadata(session_id)` — load catalog metadata without reading the timeline
- `load_session(session_id)` — load catalog metadata, visible messages, and cumulative cost from one raw timeline read
- `load_totals(session_id)` — cumulative usage and cost from the raw timeline, including compact summaries and rewound turns
- Both totals include every subagent's raw timeline, so a parent's totals cover the children's spend
- `list_sessions(*, cwd=None)` / `latest_session(...)` — scan and sort the catalog
- `search_sessions(query, *, cwd=None, limit=50)` — case-insensitive substring search over catalog titles and visible user/assistant text, returning each hit with a one-line snippet of the first body match. The per-session body text is cached in memory and re-derived when `messages.jsonl` changes (`mtime_ns` + size), so the JSONL stays the only source of truth
- `delete_session(session_id)` — remove catalog, timeline, tool output, and subagent sessions together; the caller holds the session's lock, and releasing it removes the directory. It claims every child's lock first, so a child turn running in any process raises `SessionLockedError` and nothing is deleted
- `agents_dir(session_id)` — the session's `agents/` directory
- `lock(session_id, holder)` — claim the session for this process (Session Lock), returning a `SessionLock` to `release()` or use as a context manager; raises `SessionLockedError` naming the current holder

All async methods offload file I/O to `asyncio.to_thread()`; `lock` is synchronous.
