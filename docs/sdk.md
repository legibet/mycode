# SDK

Source: `mycode/src/mycode/`

## Package

`mycode-sdk` is a standalone Python SDK for multi-turn tool-calling agents. Import name: `mycode`. Ships independently of the CLI.

Messages and blocks are plain JSON-ready dicts, typed by the TypedDicts in `mycode.messages`: `ConversationMessage`, the `ContentBlock` union (`TextBlock`, `ThinkingBlock`, `ImageBlock`, `DocumentBlock`, `ToolUseBlock`, `ToolResultBlock`, discriminated by `type`), and `RewindMarker` for raw session records. `MessageMeta` and `BlockMeta` type the SDK's own `meta` keys and accept any other key an application adds. Build them with the builders in `mycode.messages` (`text_block`, `build_message`, …). Record layout: docs/sessions.md.

## Agent

```python
from mycode import Agent, tool


@tool
def word_count(text: str) -> int:
    """Count whitespace-separated words.

    Args:
        text: Text to count.
    """

    return len(text.split())


agent = Agent(
    model="claude-sonnet-5",
    api_key="YOUR_API_KEY",
    system="You are helpful.",
    tools=[word_count],  # default: no tools registered
)

async for event in agent.achat("Hello"):
    ...
```

`achat(user_input)` drives **one user turn** as a streaming async iterator. A turn repeats `provider → tool calls → provider` internally until the assistant stops calling tools; the iterator ends when that turn is done.

`user_input` is either a `str` or a `ConversationMessage` with `role="user"`. A passed message's `content` and `meta` are kept verbatim; attachments are appended to its `content`.

`flatten_message_text(message)` joins a message's non-empty text blocks as paragraphs.

### Current date

`Agent(include_current_date=True)` tells the model the machine's local date. It is off by default; the CLI and web server turn it on.

A user message starts with a `<current_date>YYYY-MM-DD</current_date>` notice when it is the first in a request, or when it was committed on a later local date than the last notice. Tool results and messages without `meta.created_at` carry no notice, so a turn that runs past midnight learns the new date from the next user input, steer or compaction. The agent derives the notices from `meta.created_at` each time it builds a request and stores nothing: `agent.messages`, `on_persist` and the session log never contain them. docs/sessions.md, Current date notices, gives the rules.

### Attachments

```python
from mycode import Agent, Attachment

agent.run(
    "Summarize these files.",
    attachments=[
        "notes.txt",
        Attachment.path("diagram.png"),
        Attachment.bytes(pdf_bytes, media_type="application/pdf", name="report.pdf"),
    ],
)
```

`attachments` accepts `str | Path | Attachment`; bare strings and `Path` are treated as `Attachment.path(...)`. Blocks are appended to the user message in the given order, persisted, and replayed on later turns:

- A path to PNG/JPEG/GIF/WebP becomes an `image` block.
- A path to PDF becomes a `document` block.
- A path to a UTF-8 text file becomes a `<file name="…">…</file>` text block with `meta.attachment=True`.
- `Attachment.bytes(...)` with `image/png`, `image/jpeg`, `image/gif`, or `image/webp` becomes an `image` block.
- `Attachment.bytes(..., media_type="application/pdf")` becomes a `document` block.
- `Attachment.text(data, name=...)` becomes the same wrapped text block.

Document attachments support `application/pdf` only.

An unknown path, directory, unsupported binary, or missing or unsupported `media_type` raises `ValueError` before the provider is called. An image or PDF on a model that does not advertise that capability yields an `error` event.

Path attachments expand `~`; relative paths use the Python process's current working directory. An embedding application that owns a workspace should resolve its paths before passing them to the SDK.

Attachments are included in full, whatever their size; an application that accepts large files bounds them itself, as the CLI does (`docs/tools.md`, Attachments).

### `run()` synchronous wrapper

`run()` consumes `achat()` via `asyncio.run`, concatenates `text` deltas into `RunResult.text`, captures the first error message in `RunResult.error`, and keeps the last `UsageEvent` in `RunResult.usage`; after a steer that event describes only the last segment. User cancellation sets `RunResult.cancelled=True` and leaves `error=None`. `RunResult.events` keeps the non-transient events, including final `tool_done` results; live `tool_output` deltas are omitted so synchronous runs do not retain complete command streams in memory.

```python
result = agent.run("Hello")
print(result.text)
```

Because it calls `asyncio.run`, `run()` must not be invoked from inside an active event loop. Use `achat()` there. `run()` also hides individual streaming events; use `achat()` to render tool calls, reasoning, or partial text live.

### Multi-turn conversations

`agent.messages` accumulates across `achat()` and `run()` calls. Calling either method again on the same `Agent` extends the existing conversation:

```python
agent = Agent(model="...", api_key="...")

async for _ in agent.achat("hi"):
    ...
async for _ in agent.achat("follow-up that references the earlier answer"):
    ...
```

`agent.clear()` drops the in-memory history without touching the on-disk log.

Run one chat or compact operation at a time per Agent. Starting another operation or calling `clear()` while one is active raises `RuntimeError` without changing history.

### Steering a running chat

```python
async for event in agent.achat("Refactor the storage layer"):
    if event.type == "tool_start" and user_typed_something:
        agent.steer("use sqlite, not JSON files")
```

`agent.steer(message)` hands a user message to the running `achat()` for delivery at the next step boundary: after the current assistant message's tool results are committed and after any automatic compaction, before the next provider request. A running tool batch always finishes first. `message` is a `str` or a `ConversationMessage` with `role="user"`; an image or PDF the model does not support, or another role, raises `ValueError`.

It returns `True` when the steer is pending and `False` when nothing accepts it: no chat is active, the active operation is a compact, a stop was requested, or the chat has already decided to finish. Call it from the event loop running `achat()`; it is not thread-safe.

At the boundary all pending steers merge into one `user` message: each item's content blocks in order, with `meta.steer=True` and `meta.input_ids` listing each item's `meta.input_id` when it has one. Other item `meta` is dropped. The merged message is committed like any record, then a `user_message` event carries it, then the loop sends the next provider request. The chat continues even when the assistant's last message had no tool calls, so a steer sent while the final answer streams is answered in the same `achat()` call. The chat stops accepting steers in the same synchronous step that finds none pending, so an accepted steer is always delivered or still pending.

`agent.pending_steers()` returns a copy of the undelivered steers; `agent.take_steers()` removes and returns them. Steers still pending when `achat()` ends are discarded; a caller that wants them back calls `take_steers()` before the iterator finishes, for example on `cancelled`.

### Model metadata

`models.py` reads the bundled `models_catalog.json` catalog, which stores one official model list per supported provider (models.dev data via [basellm/llm-metadata](https://github.com/basellm/llm-metadata)). `resolve_model_metadata(provider=..., model=..., **overrides)` looks up the official model name, first as supplied and then without its prefix, so routed ids such as OpenRouter's `owner/model` resolve to the official entry. A match supplies all metadata fields, including reasoning efforts and reference pricing — for routed providers the pricing is the official provider's, not the router's.

`resolve_model_metadata()` applies non-`None` explicit overrides to the matched metadata. The metadata fields consumed at runtime are `reasoning_efforts`, `supports_image_input`, `supports_pdf_input`, `context_window` (compact threshold calculation), and `max_output_tokens` (provider output limit). If no model matches, unspecified fields remain `None`; `context_window` then defaults to `128000` and `max_output_tokens` to `16384`, image/PDF input is rejected, and no effort is sent.

### Reasoning effort

`Agent(reasoning_effort=...)` passes the value directly to the selected provider adapter. Pass `None` to leave the effort unspecified. The adapter converts string values to the provider's request format and may reject unsupported values.

`ModelMetadata.reasoning_efforts` lists the effort values advertised for a model. It is informational and does not validate or restrict `Agent.reasoning_effort`.

### Switching models

`agent.set_model(model, ...)` switches the model between operations and raises `RuntimeError` during one. It takes the constructor's model and endpoint arguments (`provider`, `api_key`, `api_base`, `reasoning_effort`, `legacy_max_tokens`, `max_tokens`, `context_window`, `supports_image_input`, `supports_pdf_input`) and replaces all of them: an omitted argument takes its constructor default, not the previous value, so a custom endpoint must pass `api_key` / `api_base` again. Capability fields and pricing are re-resolved as at construction. History, session, tools, hooks, `deps`, `system`, `include_current_date`, and the timeout, retry, and compact settings are kept; the next request replays the history to the new provider. Assign these fields only through `set_model()`; direct assignment leaves the derived capability fields stale. `reasoning_effort` alone may also be assigned directly.

### Cancellation

Call `agent.cancel()` from any task or thread, then continue consuming `achat()` until its terminal `cancelled` event. Repeated calls are safe; idle calls do nothing. The agent finishes cleanup before reporting the stop. Cleanup and persistence failures remain errors.

After a stop request `steer()` returns `False` and pending steers are not delivered. A merged steer message whose commit has already started finishes it, and its `user_message` event is yielded before `cancelled`.

Async tools and hooks must handle `asyncio.CancelledError` cooperatively. A tool may return its cleanup result; the runtime preserves its output, content, and metadata with `is_error=True`. Otherwise it reports `error: cancelled`. Cancelled tools skip `after_tool`, and no further tools run. Synchronous tools cannot be interrupted; `run()` may wait for their worker threads to finish.

External task cancellation propagates `CancelledError`, so `asyncio.timeout()` works normally. If you stop iterating early, use `contextlib.aclosing(agent.achat(...))` to release resources and preserve text and reasoning already emitted by the provider; `break` alone does not close the generator.

### Timeouts and retries

```python
Agent(
    request_timeout=300,  # transport timeout per provider attempt, seconds
    stream_start_timeout=60,  # max wait for the first upstream stream event
    max_retries=2,  # retries after the initial attempt
)
```

Validation: `request_timeout > 0`, `stream_start_timeout > 0`, `max_retries >= 0`. There is no disable semantics.

`stream_start_timeout` bounds everything up to the first event or chunk exposed by the upstream SDK: DNS, connect, request upload, response headers, and the wait for the initial lifecycle event or content chunk. After the stream has started, only the transport `request_timeout` applies; a stream that keeps sending heartbeats without model output has no automatic deadline and ends only via `cancel()`.

The Agent owns retries; provider SDK retries are disabled. Before reasoning or text reaches the caller, it retries connection errors, timeouts, stream-start expiry, HTTP 408/409/429/5xx, and transient stream failures identified by the provider adapter. Once reasoning or text has been emitted, failures surface as an `error` event; already-streamed reasoning/text is persisted with `meta.stop_reason="error"` and the error message in `meta.error`, and is excluded from replay. Partial, unexposed tool-call arguments do not block a retry. User cancellation is never retried, and `cancel()` interrupts a backoff wait immediately.

Backoff is exponential with jitter (0.5s initial, ×2, capped at 8s); a positive `Retry-After` header up to 60s takes precedence. Each retry emits a `retry` event carrying `attempt` (the next 1-based attempt), `max_attempts` (`max_retries + 1`), `delay_seconds`, `reason` (`connection_error` / `request_timeout` / `stream_start_timeout` / `http_status` / `provider_error`), `message`, and `status_code` when applicable. Failed attempts without usage do not change turn totals. A retried request contributes the final successful response's usage; retried compaction stores that usage on its marker.

Adapters raise `ProviderError` (`reason`, `retryable`, `status_code`, `retry_after`); a stream-start expiry that exhausts its retries raises `StreamStartTimeoutError`, a subclass distinct from cancellation. Both are exported from `mycode`.

### Streaming events

`achat()` yields `Event` values from `mycode.events`: frozen dataclasses whose `type` names the event. Match on the class, or compare `event.type`; both narrow the type. `event.to_dict()` returns the JSON-ready payload, `type` plus the fields, leaving out optional fields while they are unset (the CLI server builds its SSE payloads from it). Frozen means the attributes cannot be reassigned; the dicts and lists they hold are not copied.

```python
from mycode import TextEvent, ToolDoneEvent

async for event in agent.achat("Hello"):
    match event:
        case TextEvent(delta=delta):
            print(delta, end="")
        case ToolDoneEvent(tool_use_id=tool_use_id, is_error=True):
            print(f"\n{tool_use_id} failed")
```

| class                | `type`           | fields                                                                                     |
| -------------------- | ---------------- | ------------------------------------------------------------------------------------------ |
| `ReasoningEvent`     | `reasoning`      | `delta`                                                                                    |
| `ReasoningDoneEvent` | `reasoning_done` | `duration_ms`                                                                              |
| `TextEvent`          | `text`           | `delta`                                                                                    |
| `ToolStartEvent`     | `tool_start`     | `tool_call`: a copy of the `tool_use` block                                                |
| `ToolOutputEvent`    | `tool_output`    | `tool_use_id`, `output`, `metadata` (optional); from `streams_output=True` tools           |
| `ToolDoneEvent`      | `tool_done`      | `tool_use_id`, `output`, `is_error`, `metadata` (optional), `content` (optional)           |
|                      |                  | all three: `parent_tool_use_id` (optional), set on the events of a nested call (Nested calls) |
| `CompactEvent`       | `compact`        | `trigger` (`"auto"`); emitted after an automatic compact marker is committed               |
| `UserMessageEvent`   | `user_message`   | `message`; a merged steer message, emitted after it is committed                           |
| `RetryEvent`         | `retry`          | fields under Timeouts and retries; emitted before each new attempt                         |
| `UsageEvent`         | `usage`          | see below; emitted after every provider request and at a delivered steer                   |
| `ErrorEvent`         | `error`          | `message`; fatal for the turn, then the iterator stops                                     |
| `CancelledEvent`     | `cancelled`      | none; user stop completed, then the iterator stops                                         |

### Usage, cost, and turn duration

A `usage` event follows each successful provider request, including automatic compaction. It reports the latest context occupancy plus the turn's cumulative usage, cost, and elapsed time. A delivered steer starts a new segment of the turn: `turn_usage`, `turn_cost`, and `turn_duration_ms` restart from the merged steer message, so each `usage` event describes the current segment only. Before its `user_message`, a delivered steer emits one closing `usage` event for the segment it ends: same `context_tokens`, `turn_usage`, and `turn_cost`, with `turn_duration_ms` running to the merged steer message, so tool time after the last request is counted. `context_tokens` carries over.

```python
UsageEvent(
    context_tokens=1456,  # latest normal request's usage.total_tokens
    turn_usage={  # cumulative for the turn
        "total_tokens": 2912,
        "input_tokens": 2800,
        "output_tokens": 112,
    },
    turn_cost={
        "input": 0.0042,
        "output": 0.0081,
        "total": 0.0123,
    },
    turn_duration_ms=23400,  # turn start -> the record this event follows
)
```

- `context_tokens` is the latest normal request's context usage. It is not cumulative.
- `turn_usage` sums each reported token field. Missing fields do not clear known totals.
- `turn_cost.total` sums requests with known costs. Requests without cost are skipped; `turn_cost` is `None` only when no cost is known.
- Detailed components are summed while every known request has them. If any known request reports only `total`, the cumulative cost contains only `total`.
- `turn_duration_ms` is the difference in milliseconds between the opening user record's `meta.created_at` (the user input, or the latest merged steer message) and the assistant or automatic compact record this event follows (for a steer's closing event, the merged steer message), clamped to zero. It is not persisted; reloading the same records gives the same value. Missing, invalid, or timezone-free stamps make it `None`.
- Failed and cancelled requests without final usage do not emit an extra `usage` event, so an interrupted turn's last streamed `turn_duration_ms` stops at its last completed request.

Each completed request persists token facts in `meta.usage` and its fixed USD cost in `meta.cost`; see docs/sessions.md. `mycode.usage` holds the helpers: `add_usage(total, usage)` and `add_cost(total, cost)` fold one request into a running total, as turn totals do; a total-only cost reduces the sum to total-only. `estimate_cost(usage, pricing)` uses `ModelMetadata.pricing` from models.dev and applies long-context tiers per request. Missing cache/reasoning prices use base input/output prices. Missing required totals or prices and inconsistent token counts return `None`. OpenRouter's reported charge is persisted directly as `{"total": ...}`. Historical costs are never recomputed.

## Sessions

Persistence is opt-in. Without `session_dir` the agent runs purely in memory and touches no files. Pass a `session_dir` to turn persistence on:

```python
agent = Agent(
    model="claude-sonnet-5",
    api_key="...",
    session_dir=Path("/data/chats"),  # root directory for all sessions
    session_id="chat-42",  # subdirectory under session_dir
)
```

### What gets persisted

Every message emitted during a turn is appended as one JSONL line to `<session_dir>/<session_id>/messages.jsonl`. This includes user input, assistant responses, `thinking` blocks, each `tool_result`, and inline `compact` and `rewind` markers. The SDK never rewrites or deletes past lines.

Runtime-only fields are **not** persisted: the `system` prompt, `api_key`, `api_base`, registered `tools`, and `deps`. Per-turn `provider` and `model` travel as `meta` on the individual assistant message.

Every committed message carries `meta.created_at` (ISO-8601 UTC), stamped before `on_persist` runs and present even without a `session_dir`. A caller-supplied value is kept. docs/sessions.md covers how turn timing is derived from it.

The session subdirectory is created lazily. Constructing an `Agent` with an unused `session_id` does not write anything. `<session_dir>/<session_id>/` and `messages.jsonl` appear when the first message is persisted. The `session_dir` root is created on `Agent` construction.

### Resolving `session_dir` and `session_id`

| `session_dir` | `session_id`                                   | behaviour                                                      |
| ------------- | ---------------------------------------------- | -------------------------------------------------------------- |
| `None`        | any                                            | no persistence; a runtime-only uuid is assigned when omitted   |
| `Path(...)`   | `None`                                         | persistence on; a fresh uuid is allocated                      |
| `Path(...)`   | `"X"`, `<dir>/X/messages.jsonl` does not exist | new timeline; files are created on the first persisted message |
| `Path(...)`   | `"X"`, `<dir>/X/messages.jsonl` exists         | history auto-loaded into `agent.messages` during `__init__`    |

Construct an `Agent` with the same `(session_dir, session_id)` to resume across processes. Passing `messages=[]` or `messages=[...]` for an existing session raises `ValueError` because it would conflict with the JSONL log.

### `on_persist`

`achat(..., on_persist=coro)` and `run(..., on_persist=coro)` await `coro(message)` once per persisted message, **before** the internal store appends it. It fires for the user input, merged steer messages, the assistant response, `tool_result` messages, and `compact` events alike, and works with or without `session_dir`. Use it as a custom persistence backend, or to follow what the chat has committed (the CLI web server builds reconnect snapshots this way).

Once a commit starts, the callback and SDK append finish before cancellation is reported, and the record still joins `agent.messages`. A committed record is never rolled back; a failed one propagates the error and stays out of `agent.messages`, so memory never runs ahead of the log.

### Compaction

Before every provider request the agent estimates the context that request will send, from the last reported `meta.usage.total_tokens` and the messages added since. When the estimate reaches `context_window * compact_threshold` (default `0.8`; pass `0` to disable), the agent compacts first. It keeps a short recent tail verbatim and sends the normal request, cut where that tail starts, plus one user message that asks for a summary, so providers can reuse the cached prefix. It then commits a `compact` marker carrying `meta.trigger="auto"` and emits a `compact` event with the same trigger and a `usage` event. The pre-compact messages stay in place; provider requests see the summary followed by the tail. The rules are in `docs/sessions.md`, Context Compaction.

Automatic compaction is best-effort: when the summary request fails or returns an empty or incomplete summary, the agent logs a warning, continues the turn with the full history, and skips automatic compaction for the rest of that turn. A failure to persist the marker propagates to the caller. A user-initiated cancel inside the summary call ends the turn with `cancelled` after cleanup.

#### Manual compaction

`await agent.acompact()` (and the synchronous `agent.compact()` wrapper) compacts on demand, independent of `compact_threshold`. Both run the same summary request and persistence path as automatic compaction and **return the persisted `compact` marker** (a `ConversationMessage`, carrying `meta.trigger="manual"`); they append no user or assistant turn. Pass `on_persist=coro` to stage the marker alongside your own store, exactly as `achat` does.

Manual compaction keeps the newest step verbatim and summarizes what precedes it. It raises `NothingToCompactError` before any provider request when nothing precedes that step or no message follows the latest marker; `has_compactable_history(messages)` checks the same condition without an agent. An empty or incomplete summary raises `ValueError` and writes no marker. A `cancel()` during the summary call raises `asyncio.CancelledError` and writes no marker. If cancellation arrives after the marker commit has begun, that commit finishes before cancellation is raised; a committed marker is never rolled back. `compact()` raises `RuntimeError` inside a running event loop, matching `run()`.

```python
agent.run("Review the project")
marker = agent.compact()
agent.run("Continue with the next task")  # sends summary replay, not full history
```

See `docs/sessions.md` for the on-disk record format, the projection rule that builds the provider-facing view, and the replay rules applied by `SessionStore.load_messages`.

## Tools

Tools are opted in via `tools=[...]`; nothing is registered by default. A `streams_output=True` tool streams display text through `tool_output` events; other tools return a single `tool_done` result.

`agent.tools` is a read-only mapping from each tool's name to its `ToolSpec`, in definition order. These are the tools declared to the model, and `spec.definition` is a tool's declaration. Two tools with the same name raise `ValueError`. A model call that names any other tool returns `error: unknown tool: <name>`.

`tool_output` is ordered, append-only display text. Consumers do not insert separators. When a slow consumer exceeds the per-call pending limit, the stream drops one continuous middle segment and inserts `[live output omitted]` on its own line. `tool_done.output` remains the authoritative result.

A streaming tool reports through `ctx.emit(output="", /, *, metadata=None)`, from any thread. `metadata` is the call's metadata so far, for UIs. It replaces what the call reported before, is never trimmed, and arrives with the next `tool_output`, whose `output` is empty when no text came with it. `tool_done.metadata` is the final value.

A tool call is rejected before hooks and execution when the assistant turn has `stop_reason="length"`, the tool block has `meta.invalid_input=true`, or the provider finish reason is `unknown`. The runtime still emits `tool_start` and an error `tool_done`, persists that as a `tool_result`, and sends it in the next provider request. An `invalid_input` rejection includes the tool name, `meta.parse_error`, and the original text from `meta.raw_arguments`. A canonical `error` response is persisted with `meta.error` and ends the turn with an `error` event. `@tool` schema validation prevents invalid arguments from reaching the user function.

### Parallel calls

`parallel_safe=True` on a `ToolSpec` or `@tool` declares that the tool can run at the same time as any other parallel-safe call. Consecutive parallel-safe calls in one assistant message run concurrently, with no concurrency limit; any other call runs alone, after the calls before it finish.

- `tool_start` events come in call order. Later events of different calls interleave, so consumers match them by `tool_use_id`. Each call's own events stay in order, ending with its `tool_done`.
- Results are persisted in call order, whatever order the calls finish in.
- `before_tool` hooks of different calls never overlap and run in call order, so reviews come one at a time. A call starts as soon as its own hooks pass, so it may run while a later call is in review, and `after_tool` hooks of different calls may overlap.
- A tool error is that call's own result and does not affect the other calls. A user stop cancels every running call, and later calls do not start.

### `@tool`

`@tool` wraps a sync or `async def` function as a `ToolSpec`. Parameters are validated with Pydantic and exported as the provider JSON schema.

```python
from mycode import tool


@tool
def greet(name: str) -> str:
    """Return a friendly greeting.

    Args:
        name: Person name.
    """

    return f"hello, {name}"
```

Tool names and descriptions:

- The function name becomes the tool name. Use `@tool(name=...)` to set a different provider-facing name.
- The docstring summary becomes the tool description. Use `@tool(description=...)` to set it explicitly.
- Google-style `Args:` entries describe top-level parameters. Use `@tool(parameters={...})` to set those descriptions explicitly.
- Pydantic `Field(description=...)` describes fields inside nested models.

Unknown `parameters={...}` keys raise at decoration time.

Explicit metadata keeps schema text close to the decorator:

```python
@tool(
    name="lookup",
    description="Find entries by key.",
    parameters={"key": "Lookup key.", "limit": "Maximum results."},
)
def lookup_entries(key: str, limit: int = 10) -> list[str]: ...
```

Use Pydantic models for nested input:

```python
from pydantic import BaseModel, Field


class Replacement(BaseModel):
    old_text: str = Field(alias="oldText", description="Exact text to find.")
    new_text: str = Field(alias="newText", description="Replacement text.")


@tool(parameters={"path": "File path.", "edits": "Replacement entries."})
def replace(path: str, edits: list[Replacement]) -> str:
    """Replace text snippets."""

    ...
```

Async tools work the same way:

```python
@tool
async def fetch_url(url: str) -> str:
    """Fetch a URL and return its body."""

    import httpx2

    async with httpx2.AsyncClient() as client:
        response = await client.get(url)
        return response.text
```

The Agent awaits async tools on its event loop and runs sync tools in a worker thread, so a sync tool never blocks the stream. Sync tools cannot be interrupted once running — use them for quick operations and implement long-running or cancellable work as `async def` (see Cancellation). `await spec.execute(ctx, args)` runs a tool the same way outside the agent loop, without hooks or events.

A bare `str` return becomes the tool output replayed to the provider. Other JSON-serializable returns are dumped to JSON. Return `ToolExecutionResult` when you need `content`, `metadata`, `is_error`, or `value` (Nested calls).

### Application dependencies and `ToolContext`

`Agent(deps=...)` accepts any application-owned context object. The SDK keeps it opaque, does not persist it, and passes the same object to every tool and tool hook. Put stable per-agent dependencies here, such as a workspace path, database client, or output directory.

Annotate the first parameter of a tool as `ToolContext[Deps]` to have the runtime context injected with typed access to `ctx.deps`:

```python
from dataclasses import dataclass
from pathlib import Path

from mycode import Agent, ToolContext, tool


@dataclass(frozen=True)
class AppDeps:
    workspace: Path


@tool
def read_note(ctx: ToolContext[AppDeps], path: str) -> str:
    """Read a note from the workspace."""

    return (ctx.deps.workspace / path).read_text()


agent = Agent(model="...", api_key="...", deps=AppDeps(Path("/workspace")), tools=[read_note])
```

- `ctx.tool_call_id` carries the provider tool-call id on agent-loop calls.
- `await ctx.acall(tool, args)` calls another tool (Nested calls).
- `ctx.emit(delta)` appends display text for a `streams_output=True` tool. It is thread-safe and works from sync and async tools. Event boundaries do not imply line boundaries; the runtime may replace a continuous middle segment with `[live output omitted]` under buffer pressure. `ctx.emit(metadata=...)` reports the call's metadata so far (Tools).

### Nested calls

A tool calls another tool with `await ctx.acall(tool, args)`, passing the tool's `ToolSpec`, and gets its `ToolExecutionResult`. The called tool does not have to be one of the agent's tools.

```python
@tool
async def greet_all(ctx: ToolContext, names: list[str]) -> str:
    """Greet several people."""

    results = await asyncio.gather(*(ctx.acall(greet, {"name": name}) for name in names))
    return "\n".join(result.output for result in results)
```

Inside an agent run, the agent runs the call like one the model made:

- The call has its own id, `<parent id>/<n>`, and its own `tool_start`, `tool_output` and `tool_done` events, which carry `parent_tool_use_id`.
- It passes the `before_tool` and `after_tool` hooks. `ToolHookContext.parent` is the hook context of the calling tool.
- Calls made by one tool can run concurrently. Parallel-safe tools overlap, and any other tool runs alone among them.
- Its result goes to the calling tool only. The conversation holds the model's own call and its result.
- It ends with the calling tool at the latest: a call still running when the calling tool returns is cancelled. A user stop cancels it with the run.
- A cancelled call ends with `error: cancelled`, unless its tool had already returned. Cancelling an `acall` cancels the call it waits for.

`ctx.start_call(tool, args)` starts the same call and returns it as a task, for a tool that manages its running calls itself. On a `ToolContext` built by hand, `acall` and `start_call` run the tool directly, without hooks or events.

`ToolExecutionResult.value` holds the result as JSON-like data for a calling tool; the model gets only `output`. `ToolSpec.output_schema` is the JSON schema of `value`.

### Tool hooks

`Hooks` lets SDK callers observe or replace tool executions without changing the provider protocol or message format:

```python
import os

from mycode import Agent, Hooks, ToolExecutionResult, tool

hooks = Hooks()


@tool
def delete_file(path: str) -> str:
    """Delete a file.

    Args:
        path: Path of the file to delete.
    """

    os.remove(path)
    return f"deleted {path}"


@hooks.before_tool
async def protect_dotfiles(ctx):
    if ctx.tool_name == "delete_file" and str(ctx.tool_input.get("path") or "").startswith("."):
        return ToolExecutionResult(output="error: blocked by hook", is_error=True)
    return None


@hooks.after_tool
async def audit(_ctx, _result):
    return None


agent = Agent(model="...", api_key="...", tools=[delete_file], hooks=hooks)
```

`ToolHookContext[Deps]` carries the same `deps` object as `ToolContext[Deps]`, plus `session_id`, `provider`, `model`, `tool_call_id`, `tool_name`, `tool_input`, `tool` (the `ToolSpec`), and `parent` (the hook context of the calling tool for a nested call, else `None`). `tool_input` is recursively frozen: nested dicts become `MappingProxyType` and lists become tuples. Hooks cannot mutate what the UI shows or the tool receives.

- `before_tool(ctx)` hooks run in registration order. Returning `None` continues; returning a `ToolExecutionResult` skips the real tool and uses that result.
- `after_tool(ctx, result)` hooks run in registration order for both real and skipped results. Returning `None` keeps the current result; returning a `ToolExecutionResult` replaces it for later hooks and the final `tool_done` event.
- `tool_start` is emitted before `before_tool` runs, so a hook that blocks (e.g. waiting on an external review) keeps the call visible in the event stream while it waits.
- `before_tool` exceptions become `ToolExecutionResult(output="error: tool hook failed: ...", is_error=True)`, the real tool is not run, and later `before_tool` hooks are skipped.
- `after_tool` exceptions are logged and the existing tool result is forwarded unchanged. Later `after_tool` hooks are skipped. Hooks that need to fail closed (e.g. redaction) must catch internally and return an explicit error result.
- Cancelled tools skip `after_tool`. A `before_tool` hook that requests a stop may finish with an error result, preserving its refusal reason. Results from externally interrupted hooks are discarded; no later hooks or tools run.
- Streaming tools still stream `tool_output` during real execution. If a `before_tool` hook skips the tool, no live `tool_output` events are emitted.
