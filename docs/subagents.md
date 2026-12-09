# Subagents

Sources: `cli/src/mycode_cli/agent_tool.py`, `cli/src/mycode_cli/runtime.py`

The `agent` tool hands a task to a subagent: a child agent that works in its own session, stored under the parent's (`docs/sessions.md`, Subagent sessions). The parent's history holds only the call, its result, and the notification of a background agent. The TUI, the web server, and `mycode run` register the tool. A subagent does not, so subagents never nest.

## Parameters

| parameter     | type   | meaning                                                                    |
| ------------- | ------ | -------------------------------------------------------------------------- |
| `description` | string | Three to five words naming the task, shown in both UIs                     |
| `prompt`      | string | The task; the child starts with an empty conversation                      |
| `model`       | string | One of the usable `subagent.models`; the parameter is absent when none is |
| `effort`      | string | `low`, `medium`, `high` or `xhigh`                                        |
| `permission`  | string | `readonly`, `safe`, `standard` or `yolo`, at most the parent's level      |
| `background`  | bool   | Return at once and deliver the result when the child finishes             |
| `resume`      | string | Agent id from an earlier call: continue that child                         |

`model`, `effort` and `permission` set the child's settings (Child). A new child takes the defaults for those the call leaves out; a resumed one keeps its own. The parameters and the tool description do not depend on the parent's permission, so changing it does not change the tool definition the parent's requests send.

## Child

The child's system prompt is the parent's (`AGENTS.md`, skills), with the base prompt replaced by a paragraph saying that the child carries out a task for another agent and that its final message goes to that agent instead of the user. Its first message is `prompt`.

Every turn of the child is built with three settings: each is the call's parameter when given, else on a resume the value its latest turn stored in `agent.json`, else the default below. Each turn stores the values it ran with.

The child's model defaults to the first usable entry of `subagent.models` (`docs/config.md`), else the parent's provider and model. References resolve like `--model` (`docs/cli.md`, Model selection), preferring the parent's provider. When the parent agent is built, a `subagent.models` entry that does not resolve is dropped with a warning. A new model replays the child's history like a model switch (`docs/sdk.md`, Switching models).

The child's reasoning effort defaults to the parent's. When the child's model does not accept that value, the child uses the next higher effort the model accepts, or its highest. A model that accepts no effort, or no effort to start from, leaves it to the provider's default, stored as `null`; a resume keeps that too.

The child's permission level defaults to the parent's, and a higher one is lowered to the parent's level at the time of the turn. The child keeps the parent's mode, except that a background child always runs in `deny` mode, because nobody can answer its requests. The level and mode only decide which calls pass (`docs/tools.md`, Permissions): the child always has the parent's tools and MCP servers, and a call it may not make is denied with an error naming the level it needs. A blocking child's approval requests go to the user through the parent, labeled with the description. Denying one stops the parent's turn, and the child with it.

The child has no `agent` tool and no job registry, so its `bash` cannot run in the background. There is no limit on running children and no timeout.

The child uses the parent's MCP connections, and calls a server's tools the way the parent does (`docs/tools.md`, Code mode).

## Calls and results

A new child gets a generated id (a uuid hex). As soon as the child exists, the call emits a `tool_output` with empty text and metadata `{"session_id", "background"}`, so a UI can link the running call to its child. Every result carries the same fields.

While a blocking call runs, it streams one line per child step: `Read <path>`, `Write <path>`, `Edit <path>`, `Bash <command>`, `WebFetch <url>`, `WebSearch <query>`, `Python <description>`, `SearchTools <query>`, the name of any other tool, and the first line of each text reply. A call made by the code of a `python` call is indented under its line. These lines are not persisted. A completed call returns the child's final reply and a notice:

```text
<final reply>

[Agent <id> finished. Continue it with resume="<id>".]
```

A failed or cancelled turn returns the text the child produced, then `error: <reason>`, with `is_error=true`. A cancelled turn's reason tells the model how to continue:

```text
error: cancelled by the user after 7 tool calls; the agent's transcript is kept, continue it with resume="<id>"
```

Cancelling the parent's turn cancels its blocking children. The result metadata is for the UIs:

```json
{"session_id": "<child id>", "background": false, "status": "completed", "tool_calls": 12, "duration_ms": 45210, "usage": {...}, "cost": {"total": 0.03}}
```

`status` is `completed`, `failed`, or `cancelled`. `usage` and `cost` sum the records the turn added to the child session.

## Background agents

With `background=true`, the call registers a background job (`docs/tools.md`, Background commands) and returns `Started agent in background: <description>` and `Agent id: <id>`. When the child's turn ends, the parent receives a notification that reads `Agent finished: <description>`, followed by the reply in the blocking format without the notice. Delivery, Stop, and lifecycle follow background commands. A stopped agent still delivers its result, with `status: "cancelled"`. `mycode run` has no job registry and returns `error: background agents are not available in this mode`.

## Resume

A resume of a running background child sends `prompt` to its current turn as a steer and returns `Message delivered to running agent <id>`. A running turn keeps its settings, so a steer that gives `model`, `effort` or `permission` is refused. A child that is finishing its turn refuses with `error: agent <id> is finishing; wait for its result, then resume it`.

Any other resume starts a new turn in the child session, blocking or in the background, with the settings described in Child. Turns of one child run one at a time.

## Errors

| result                                                    | cause                                       |
| --------------------------------------------------------- | ------------------------------------------- |
| `error: invalid agent id: '<id>'`                         | `resume` does not match `^[A-Za-z0-9_-]{1,128}$` |
| `error: unknown agent id: <id>`                           | `resume` names no child                     |
| `error: unknown model: <model>; available: ...`           | `model` is not a usable `subagent.models` entry |
| `error: agent <id> is running; its model, effort and permission can change once its turn has ended` | a steer gives `model`, `effort` or `permission` |
| `error: session <id> is in use by ...`                    | another process holds the child             |
