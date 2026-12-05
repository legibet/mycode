# mycode — Agent Context

Always-loaded context for agent runs on this project. Detailed specs live in `docs/`.

## Product

`mycode` is a minimal coding agent shipped as two PyPI packages:

- `mycode-sdk` (import `mycode`) — the runtime: agent loop, message format, session store, provider adapters, and the tool runtime. Lightweight, suitable for embedding the agent in other Python apps.
- `mycode-cli` (import `mycode_cli`) — the interactive CLI and FastAPI web server built on top of the SDK, including local file/shell tools and configurable web access.

## Project Layout

```text
mycode/src/mycode/        # SDK package
  agent.py                # agent loop (Agent, achat, run)
  events.py               # streaming events yielded by achat (dataclasses)
  messages.py             # internal block-based message format
  compact.py              # context compaction rules (pure functions)
  tools.py                # ToolSpec, ToolContext, @tool
  hooks.py                # before_tool / after_tool hook protocol
  session.py              # append-only JSONL timeline and rewind replay
  models.py               # bundled model metadata lookup
  usage.py                # token usage and USD cost (build, sum, estimate)
  models_catalog.json     # generated; source: scripts/update_models_catalog.py
  providers/              # one file per protocol family
    base.py               # ProviderAdapter ABC + prepare_messages()
    anthropic_like.py     # anthropic, moonshotai, minimax
    gemini.py             # google, google_vertex
    openai_responses.py   # openai, xai
    openai_chat.py        # alibaba, openai_chat, deepseek, zai, openrouter

cli/src/mycode_cli/       # CLI + FastAPI web server
  main.py                 # Typer entrypoint: commands, options, `run` output formats
  runtime.py              # build_agent() shared by TUI and server; subagent building and host
  sessions.py             # CLI session catalog and lifecycle
  workspace.py            # CLI workspace/tool dependency context
  tools.py                # local tools (read, write, edit, bash)
  web_tools.py            # configurable webfetch / websearch tools
  mcp.py                  # MCP servers: connections, their tools as ToolSpec / ToolModule
  codemode.py             # python tool: runs model-written code that calls tools as functions
  attachments.py          # files attached to a user message: what the model gets for each
  agent_tool.py           # agent tool: subagent turns, blocking or background, resume
  agents.py               # subagent definitions: built-in general + agents/*.md discovery
  config.py               # layered JSON config, config validation, provider resolution, paths
  state.py                # remembered provider/model/effort (~/.mycode/cli.json)
  permissions.py          # tool permission policy + before_tool hook
  system_prompt.py        # base prompt + AGENTS.md + skills discovery
  tui/                    # interactive terminal chat (chat.py, terminal.py, render.py, markdown.py, theme.py)
  server/                 # FastAPI app, routers, run_manager, schemas; settings router validates config writes

web/src/                  # React + Vite UI
  hooks/useChat.ts        # chat state + SSE streaming
  utils/messages.ts       # buildRenderMessages(): canonical blocks → UI messages

scripts/
  update_models_catalog.py  # regenerates mycode/src/mycode/models_catalog.json
  release.sh                # bumps versions + builds wheels for both packages
```

## Message Model

One block-based JSON format is used at runtime and persisted to JSONL. Block types: `text` · `image` · `thinking` · `tool_use` · `tool_result`. Persisted roles: `user` · `assistant`, plus inline `compact` and `rewind` markers. Tool results persist as `user` messages carrying `tool_result` blocks; provider-specific extras live in `meta.native`. `thinking` blocks are first-class session data — persisted, replayed to providers, and shown in UI. The agent substitutes post-compact history per request (`compact.project`); visible state and JSONL keep the real history. A subagent's transcript is a child session in `<session>/agents/<child_id>/`; the parent's history holds only the `agent` call, its result, and any background notification. Schema, record types, and replay rules: `docs/sessions.md`.

## Agent Loop

Per user turn (`mycode/src/mycode/agent.py`):

1. Append user message to session.
2. Call provider adapter → stream events to CLI/server.
3. Persist assistant message to JSONL.
4. Execute tool calls locally. A tool's own calls to other tools (`ToolContext.acall`) run as nested calls: same hooks, own events carrying `parent_tool_use_id`, results kept out of the history.
5. Append `user` tool-result message.
6. Repeat until no tool calls; `max_turns` defaults to unlimited.
7. Before every provider request (step 2), compact first when the last reported `total_tokens` plus an estimate of later messages ≥ `context_window × compact_threshold` (default `0.8`).

## Provider Adapters

All adapters implement `ProviderAdapter.stream_turn()`; canonical → wire-format projection lives in `prepare_messages()`. Adapter ids, env vars, effort mapping, and image/PDF serialization: `docs/providers.md`. Most adapter regressions come from missing replay shapes (native thought signatures, empty `reasoning_content` markers, function-call id matching).

## SSE Contract

Runs stream over `GET /api/runs/{run_id}/stream`; every event carries a monotonically increasing `seq`. Event names and payload shapes are a cross-component contract — changes must land in server, CLI, and web UI together. Full contract: `docs/api.md`; SDK event variants: `docs/sdk.md`.

## Detailed Specs

Read the relevant doc before related changes.

| Area                                                                                                         | Doc                                           |
| ------------------------------------------------------------------------------------------------------------ | --------------------------------------------- |
| `mycode/src/mycode/agent.py`, `events.py`, `messages.py`, `tools.py`, `hooks.py`, `models.py`, `usage.py`    | `docs/sdk.md`                                 |
| `mycode/src/mycode/session.py`, `cli/src/mycode_cli/sessions.py`, anything touching JSONL / compact / rewind | `docs/sessions.md`                            |
| `mycode/src/mycode/providers/*`                                                                              | `docs/providers.md`                           |
| `cli/src/mycode_cli/main.py` (commands, options, `run` output)                                               | `docs/cli.md`                                 |
| `cli/src/mycode_cli/tools.py`, `web_tools.py`, `mcp.py`, `codemode.py`, `attachments.py`, `permissions.py`   | `docs/tools.md`                               |
| `cli/src/mycode_cli/agent_tool.py`, `agents.py`, subagent building in `runtime.py`                           | `docs/subagents.md`                           |
| `cli/src/mycode_cli/server/**` or any SSE event / route                                                      | `docs/api.md`                                 |
| `cli/src/mycode_cli/config.py`, `state.py`                                                                   | `docs/config.md`                              |
| `cli/src/mycode_cli/system_prompt.py` (skills / instructions discovery)                                      | `cli/README.md`                               |
| `web/**`                                                                                                     | `docs/web.md`                                 |
| Cross-cutting changes (e.g. a new SSE event)                                                                 | `docs/api.md` + `docs/sdk.md` + `docs/web.md` |

## Commit Conventions

Format: `type(scope): description`.

Examples:

```text
feat(web): add tool duration display
fix(sdk): handle empty tool result in compact
feat(sdk): add tool decorator
refactor(cli): unify provider switcher
docs: update SSE contract in AGENTS.md
```

## Dev Workflow

```bash
uv sync --dev                                          # install/update Python deps
pnpm --dir web install                                 # install web deps

uv run mycode                                          # start the CLI
just dev                                               # backend API + Vite dev together
just check                                             # ruff check + format check, ty, web typecheck, oxfmt + oxlint check
just test                                              # Python + web tests
just ci                                                # check + test
just fmt                                               # ruff fix/format + oxfmt + oxlint --fix
```

Releases are cut by `scripts/release.sh`, which bumps the `mycode-sdk` and `mycode-cli` versions in their `pyproject.toml`, refreshes the CLI's pin on `mycode-sdk`, builds both wheels, and tags the repo.

Regenerate `mycode/src/mycode/models_catalog.json` with:

```bash
uv run python scripts/update_models_catalog.py
```
