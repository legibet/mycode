# Configuration

Source: `cli/src/mycode_cli/config.py`

## Config Files

Loaded in order (later values override earlier):

1. `~/.mycode/config.json` — global
2. `.mycode/config.json` files from `project` to `cwd`

`project` is the nearest parent directory containing `.git`. When no `.git` is found, `project` is `cwd`.

Explicit request args (CLI flags, API params) override both.

Config resolution: `get_settings(cwd)` → returns `Settings` dataclass.

The web UI's settings panel edits **only the global file**; project-level files
continue to override it. Config document validation and runtime resolution live
in `cli/src/mycode_cli/config.py`; the settings API only reads/writes the global
file and adapts it for the UI.

## Schema

```json
{
  "compact_threshold": 0.8,
  "permission": {
    "level": "safe",
    "mode": "ask"
  },
  "web": {
    "fetch": "local",
    "search": "off",
    "tavily": {"api_key": "${TAVILY_API_KEY}"},
    "exa": {"api_key": "..."}
  },
  "subagent": {
    "models": ["deepseek/deepseek-v4-flash", "claude-sonnet-5-5"]
  },
  "full_codemode": false,
  "mcp": {
    "servers": {
      "github": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-github"],
        "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"},
        "permission": "standard"
      },
      "linear": {
        "url": "https://mcp.linear.app/mcp",
        "headers": {"Authorization": "${LINEAR_AUTHORIZATION}"},
        "description": "Linear issues",
        "timeout": 120
      }
    }
  },
  "providers": {
    "<name>": {
      "type": "<adapter-id>",
      "models": {
        "model-a": {
          "context_window": 400000,
          "max_output_tokens": 128000,
          "reasoning_efforts": ["low", "medium", "high"],
          "supports_image_input": true,
          "supports_pdf_input": true
        },
        "model-b": {}
      },
      "base_url": "https://...",
      "api_key": "sk-..." or "${ENV_VAR_NAME}"
    }
  }
}
```

### Fields

- `compact_threshold` — fraction of context window that triggers compaction; `false` or `0` disables; range `[0, 1]`; default `0.8`
- `permission` — CLI tool execution permissions. String shorthand (`"safe"`) sets the level and keeps the current/default mode; object form accepts `level` and `mode`
- `permission.level` — how much the agent may run automatically: `readonly` · `safe` · `standard` · `yolo`; default `safe`
- `permission.mode` — what to do outside the selected level: `ask` or `deny`; default `ask`. Non-interactive `mycode run` treats `ask` as `deny`
- `web.fetch` — `local`, `tavily`, or `exa`; default `local`. `webfetch` is always registered.
- `web.search` — `off`, `tavily`, or `exa`; default `off`. `websearch` is registered only when a provider is selected. Use explicit `off` in a project config to override a provider inherited from the global config.
- `web.tavily.api_key` / `web.exa.api_key` — literal value or `${ENV_NAME}` reference, shared by fetch and search for that provider
- `subagent.models` — model references (`docs/cli.md`, Model selection) the model may choose from for a new subagent; the first usable one is the subagents' default model (`docs/subagents.md`). Default `[]`: subagents run on the session's model and the model has no choice. A later layer replaces the list. The web settings panel keeps it but does not edit it
- `full_codemode` — `true` makes the local tools functions the model calls from the code it gives the `python` tool, as it calls the tools of MCP servers (`docs/tools.md`, Code mode). Default `false`: the model calls the local tools itself
- `mcp.servers.<name>` — an MCP server (see MCP Servers). The name starts with a letter or digit, has only letters, digits, `_` and `-`, and no `__`; two names that differ only in `-` versus `_` are rejected because they make the same Python module. A later layer replaces a server of the same name as a whole
- `mcp.servers.<name>.command` / `.args` / `.env` — a local server spoken to over stdio: the command, its argument list, and environment variables added to the child's minimal environment (`HOME`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, `USER`)
- `mcp.servers.<name>.url` / `.headers` — a Streamable HTTP server: its `http://` or `https://` endpoint and the HTTP headers sent with every request. Exactly one of `command` and `url` is set
- `env` and `headers` values — literal value or `${ENV_NAME}` reference to the whole value, read when the server connects; an unset reference makes the connection fail
- `mcp.servers.<name>.permission` — the permission level a call of any of the server's tools needs: `readonly` · `safe` · `standard` · `yolo`; default `yolo`
- `mcp.servers.<name>.description` — one line telling the model what the server is for; default: the description, title or name the server reports
- `mcp.servers.<name>.timeout` — seconds one tool call may take; positive integer; default `300`
- `mcp.servers.<name>.direct` — `true` gives the model each of the server's tools with its full definition in every request, to call itself, in place of a Python module whose functions it looks up. Meant for a server with a few tools used often. `full_codemode` overrides it. Default `false`
- `providers.<name>` — a provider name must not contain `/`, which separates provider and model in a `provider/model` reference (`docs/cli.md`, Model selection)
- `providers.<name>.type` — internal adapter id (see `docs/providers.md`). Required for custom aliases. Built-in providers can omit `type` when the key matches their adapter id.
- `providers.<name>.models` — model map. Keys are model ids shown in UI. Values can override the bundled model metadata for that exact model.
- `providers.<name>.models.<model>.context_window` — override the model context window
- `providers.<name>.models.<model>.max_output_tokens` — override the provider output limit
- `providers.<name>.models.<model>.reasoning_efforts` — override the model's available effort values; an empty list disables effort selection for that model
- `providers.<name>.models.<model>.supports_image_input` — override image input support
- `providers.<name>.models.<model>.supports_pdf_input` — override PDF input support
- `providers.<name>.api_key` — literal value or `${ENV_NAME}` reference
- `providers.<name>.base_url` — override the adapter's default base URL
- `providers.<name>.supports_reasoning_effort` — opt-in (default `false`) for a generic `openai_chat` endpoint that accepts the standard top-level `reasoning_effort`. Ignored for other provider types, which declare effort support in their adapter
- `providers.<name>.legacy_max_tokens` — opt-in (default `false`) for a generic `openai_chat` endpoint that only implements the legacy `max_tokens` field and would silently drop the default `max_completion_tokens`. Ignored for other provider types, which send the field their endpoint defines

## Provider Authentication Resolution

For a resolved provider (`_resolve_provider_runtime` in `config.py`):

1. Config `api_key`
   - `${ENV_NAME}` — dereferenced from env at resolution time
   - plain string — used as-is
2. Provider adapter's built-in default env vars (e.g., `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`)

If no API key is found at any step and the adapter cannot authenticate from ambient environment state (`can_authenticate_from_env()`), resolution raises an error listing which env vars were checked. Otherwise the provider resolves with `api_key` unset — e.g. a configured `google_vertex` entry using ADC via `GOOGLE_CLOUD_PROJECT`.

Web provider keys follow the same explicit-reference behavior:

1. Literal `web.<provider>.api_key`
2. Explicit `${ENV_NAME}`; an unset reference is a call-time configuration error
3. When `api_key` is omitted, `TAVILY_API_KEY` or `EXA_API_KEY`
4. Tavily uses its keyless mode when still unset; Exa returns a call-time configuration error

Loading config and building an agent do not require web keys. Selecting a web provider is the opt-in; provider errors never switch to local or another provider.

## Provider Resolution

`resolve_provider(settings, provider_name=..., model=...)` returns a `ResolvedProvider`:

1. If `provider_name` given: resolve it as a configured alias or raw provider id; failures raise.
2. Otherwise use the first available provider: configured providers in config order, then env-discoverable built-in providers.
3. If none is available: raise an error listing the checked env vars.

Without `model`, the provider's first configured model is used, else the adapter's first default model.

For configured entries, availability is resolved in this order:

1. If `api_key` is an explicit `${ENV_NAME}` reference, that environment variable must be set.
2. A literal `api_key` makes the entry available.
3. Otherwise, use the adapter's `can_authenticate_from_env()` result.

Auto-discovery is narrower: only providers with `auto_discoverable=True` and a built-in API key env var set; `can_authenticate_from_env()` is not consulted. So `GOOGLE_CLOUD_API_KEY` auto-discovers `google_vertex` while `GOOGLE_CLOUD_PROJECT` alone does not — ADC users opt in with a configured entry such as `{"type": "google_vertex"}`, which `GOOGLE_CLOUD_PROJECT` then makes available.

`ResolvedProvider.metadata` is the model's catalog metadata with its config overrides applied. `ResolvedProvider.reasoning_efforts` lists the efforts the endpoint accepts for the model: empty when the adapter takes no effort, or for a generic `openai_chat` provider without `supports_reasoning_effort`. `ResolvedProvider.with_reasoning_effort(value)` is the one validation point for a requested effort (CLI `--effort`, TUI `/effort`, web `/api/chat`).

## Remembered Selection

`~/.mycode/cli.json` stores the provider and model last chosen with TUI `/model`, and the effort chosen with `/effort` for each provider/model. `mycode` and `mycode run` start from them; `--provider`, `--model`, and `--effort` override them for one run and are not saved. A `--model` id that several providers list prefers the remembered provider (`docs/cli.md`, Model selection).

When a remembered value is no longer valid:

- provider unavailable: the first available provider (see Provider Resolution)
- model no longer listed by the provider: the provider's first model
- effort unsupported by the model: `auto`

## Reasoning Effort

Controls how much thinking a model does.

Available values come from the selected model's metadata or its `reasoning_efforts` override. TUI and Web prepend `auto`; models without values show no effort control. Without an explicit request or a remembered choice for the model, effort is `auto`.

- `mycode --effort <level>` and `mycode run --effort <level>` override effort for one session or run without remembering it
- TUI `/effort` and the Web input control remember effort per provider/model: the CLI in `~/.mycode/cli.json` (see Remembered Selection), the Web UI in `localStorage`
- See `docs/providers.md` for per-adapter mapping details

## Tool Permissions

`permission.level` controls which tool calls run without asking:

- `readonly` — clear read-only actions under `project`, discovered skill reads, and simple read-only shell commands
- `safe` — `readonly` plus `project`-local `write`/`edit`
- `standard` — `safe` plus ordinary shell commands
- `yolo` — allow all tool calls

With `mode: "ask"` the TUI and web prompt for approval outside the level; `"deny"` rejects without prompting. The classification rules — the level of each shell command, the webfetch trust boundary — are specified in `docs/tools.md`.

## MCP Servers

Source: `cli/src/mycode_cli/mcp.py`

Servers are connected on first use, and every session of the process with the same config shares the connection. A stdio server starts in the session's `cwd`, and its stderr is appended to `~/.mycode/logs/mcp-<name>.log` (or under `$MYCODE_HOME`).

A server that fails to connect, or does not answer within 30 seconds, is logged and left out. It is tried again after 60 seconds, or at once when its config changes. When a connected server exits, calls to its tools fail until it is connected again.

The web server connects when it builds a session's agent, so each chat request gets the servers connected at that time. The terminal UI and `mycode run` connect once at startup: a server that fails or exits stays out until the next start.

Each MCP tool is named `mcp__<server>__<tool>`, with characters other than letters, digits, `_` and `-` replaced by `_`. A tool whose name is longer than 64 characters, or already taken, is skipped with a warning. Calls and results are described in `docs/tools.md`, MCP tools.

## Project Boundary

Config, instructions, and skill discovery walk from `project` to `cwd`, so nearer files have higher priority. Tool permissions treat paths inside `project` as project-local and require approval for paths outside `project`.

## Sessions Directory

`resolve_sessions_dir()` → `~/.mycode/sessions/` (or `$MYCODE_HOME/sessions/`). See `docs/sessions.md`.

## Port

Server port: the `--port` CLI flag, else the `PORT` env var, else `8000`.
