"""Tests for CLI permission classification and hooks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from mycode import Agent, ConversationMessage, Event, SessionStore, ToolDoneEvent, tool
from mycode.providers.base import MessageDone
from mycode.tools import ToolContext, ToolExecutionResult, ToolSpec
from mycode_cli.config import McpConfig, McpServerConfig, PermissionConfig, Settings, WebConfig
from mycode_cli.permissions import (
    ToolReviewCallback,
    ToolReviewDecision,
    ToolReviewRequest,
    _classify_bash,
    build_permission_hooks,
)
from mycode_cli.system_prompt import Skill
from mycode_cli.workspace import CliDeps


@dataclass(frozen=True)
class _CallOutcome:
    done: ToolDoneEvent
    executed: bool
    reviewed: list[ToolReviewRequest]
    events: list[Event]


async def _run_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, Any],
    *,
    permission: PermissionConfig,
    cwd: Path | None = None,
    project: Path | None = None,
    tool_output_dir: Path | None = None,
    skills: list[Skill] | None = None,
    mcp: McpConfig | None = None,
    review_decision: ToolReviewDecision | None = None,
) -> _CallOutcome:
    executed = False

    async def runner(_ctx: ToolContext[Any], _args: dict[str, Any]) -> ToolExecutionResult:
        nonlocal executed
        executed = True
        return ToolExecutionResult(output="ran")

    spec = ToolSpec(
        name=tool_name,
        description="Stub tool.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": True},
        runner=runner,
    )
    reviewed: list[ToolReviewRequest] = []

    review: ToolReviewCallback | None = None
    if review_decision is not None:

        async def _review(request: ToolReviewRequest) -> ToolReviewDecision:
            reviewed.append(request)
            return review_decision

        review = _review

    project_dir = project or tmp_path
    work_cwd = cwd or project_dir
    out_dir = tool_output_dir or (tmp_path / "tool-output")
    settings = Settings(
        providers={},
        cwd=str(work_cwd),
        project=str(project_dir),
        permission=permission,
        mcp=mcp or McpConfig(),
        config_paths=[],
    )
    hooks = build_permission_hooks(settings, skills=skills or [], review=review)
    agent = Agent(
        model="test",
        provider="openai",
        tools=[spec],
        hooks=hooks,
        deps=CliDeps(cwd=work_cwd, tool_output_dir=out_dir, web=WebConfig()),
    )

    turns: list[ConversationMessage] = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "call-1", "name": tool_name, "input": tool_input}],
            "meta": {"stop_reason": "tool_use"},
        },
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]

    class Adapter:
        async def stream_turn(self, _request: object):
            yield MessageDone(turns.pop(0))

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _: Adapter())
    events = [event async for event in agent.achat("go")]
    done = next(event for event in events if isinstance(event, ToolDoneEvent))
    return _CallOutcome(done=done, executed=executed, reviewed=reviewed, events=events)


@pytest.mark.parametrize(
    ("permission", "tool_name", "tool_input", "executed", "review_count", "output"),
    [
        pytest.param(
            PermissionConfig(level="safe", mode="ask"),
            "read",
            {"path": "src/app.py"},
            True,
            0,
            "ran",
            id="below-level-allowed",
        ),
        pytest.param(
            PermissionConfig(level="safe", mode="ask"),
            "write",
            {"path": "src/app.py"},
            True,
            0,
            "ran",
            id="at-level-allowed",
        ),
        pytest.param(
            PermissionConfig(level="safe", mode="ask"),
            "webfetch",
            {"url": "https://example.test"},
            True,
            1,
            "ran",
            id="above-level-asks",
        ),
        pytest.param(
            PermissionConfig(level="safe", mode="deny"),
            "webfetch",
            {"url": "https://example.test"},
            False,
            0,
            "error: permission denied: webfetch call needs level standard, this agent allows safe",
            id="above-level-denied",
        ),
        pytest.param(
            PermissionConfig(level="standard", mode="deny"),
            "bash",
            {"command": "rm -rf dist"},
            False,
            0,
            "error: permission denied: bash call needs level yolo, this agent allows standard",
            id="yolo-bash-denied-at-standard",
        ),
        pytest.param(
            PermissionConfig(level="yolo", mode="deny"),
            "bash",
            {"command": "rm -rf dist"},
            True,
            0,
            "ran",
            id="yolo-allows-all",
        ),
    ],
)
async def test_permission_decision_uses_level_then_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    permission: PermissionConfig,
    tool_name: str,
    tool_input: dict[str, Any],
    executed: bool,
    review_count: int,
    output: str,
) -> None:
    outcome = await _run_tool(
        tmp_path,
        monkeypatch,
        tool_name,
        tool_input,
        permission=permission,
        review_decision="allow",
    )

    assert outcome.executed is executed
    assert len(outcome.reviewed) == review_count
    assert outcome.done.output == output
    assert outcome.done.is_error is (not executed)


@pytest.mark.parametrize(
    ("tool_name", "cwd_rel", "path", "executed", "output"),
    [
        pytest.param("read", ".", "src/app.py", True, "ran", id="read-in-project"),
        pytest.param(
            "write",
            ".",
            "src/app.py",
            False,
            "error: permission denied: write call needs level safe, this agent allows readonly",
            id="write-in-project",
        ),
        pytest.param(
            "edit",
            "apps/api",
            "{project}/README.md",
            False,
            "error: permission denied: edit call needs level safe, this agent allows readonly",
            id="edit-in-project-from-subdir",
        ),
        pytest.param("read", ".", "../tool-output/webfetch-call.md", True, "ran", id="read-tool-output"),
        pytest.param("read", ".", "../skills/demo/SKILL.md", True, "ran", id="read-skill"),
        pytest.param(
            "read",
            ".",
            "../tool-output-other/note.md",
            False,
            "error: permission denied: read call needs level yolo, this agent allows readonly",
            id="read-tool-output-sibling-prefix",
        ),
        pytest.param(
            "write",
            ".",
            "../tool-output/note.md",
            False,
            "error: permission denied: write call needs level yolo, this agent allows readonly",
            id="write-tool-output",
        ),
        pytest.param(
            "edit",
            ".",
            "../outside.py",
            False,
            "error: permission denied: edit call needs level yolo, this agent allows readonly",
            id="edit-outside-project",
        ),
    ],
)
async def test_file_tools_enforce_project_boundary_and_external_read_exceptions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    cwd_rel: str,
    path: str,
    executed: bool,
    output: str,
) -> None:
    project = tmp_path / "project"
    cwd = project / cwd_rel
    cwd.mkdir(parents=True, exist_ok=True)
    skill = Skill(
        name="demo",
        description="Demo skill",
        path=str((tmp_path / "skills" / "demo" / "SKILL.md").resolve()),
        body="",
    )

    outcome = await _run_tool(
        tmp_path,
        monkeypatch,
        tool_name,
        {"path": path.format(project=project)},
        permission=PermissionConfig(level="readonly", mode="deny"),
        cwd=cwd,
        project=project,
        tool_output_dir=tmp_path / "tool-output",
        skills=[skill],
    )

    assert outcome.executed is executed
    assert outcome.done.output == output
    assert outcome.done.is_error is (not executed)


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "denied_output", "preview"),
    [
        pytest.param(
            "webfetch",
            {"url": "https://example.test"},
            "error: permission denied: webfetch call needs level standard, this agent allows readonly",
            "https://example.test",
            id="webfetch",
        ),
        pytest.param(
            "websearch",
            {"query": "python docs"},
            "error: permission denied: websearch call needs level standard, this agent allows readonly",
            "python docs",
            id="websearch",
        ),
        pytest.param(
            "agent",
            {"description": "Find the config loader", "prompt": "..."},
            "error: permission denied: agent call needs level safe, this agent allows readonly",
            "Find the config loader",
            id="agent",
        ),
        pytest.param(
            "bash",
            {"command": "pytest -q", "background": True},
            "error: permission denied: bash call needs level standard, this agent allows readonly",
            "pytest -q (background)",
            id="background-bash",
        ),
        pytest.param(
            "mcp__github__get_issue",
            {"number": 7, "with": {"comments": False, "labels": ["a"]}},
            "error: permission denied: mcp__github__get_issue call needs level standard, this agent allows readonly",
            '{"number": 7, "with": {"comments": false, "labels": ["a"]}}',
            id="mcp-configured-with-args",
        ),
        pytest.param(
            "mcp__github__list_issues",
            {},
            "error: permission denied: mcp__github__list_issues call needs level standard, this agent allows readonly",
            "",
            id="mcp-configured-empty-args",
        ),
        pytest.param(
            "mcp__other__get_issue",
            {},
            "error: permission denied: mcp__other__get_issue call needs level yolo, this agent allows readonly",
            "",
            id="mcp-unconfigured-server",
        ),
    ],
)
async def test_tool_tier_and_review_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, Any],
    denied_output: str,
    preview: str,
) -> None:
    mcp = McpConfig(servers={"github": McpServerConfig(command="gh-mcp", permission="standard")})

    denied = await _run_tool(
        tmp_path,
        monkeypatch,
        tool_name,
        tool_input,
        permission=PermissionConfig(level="readonly", mode="deny"),
        mcp=mcp,
    )
    assert denied.executed is False
    assert denied.done.is_error is True
    assert denied.done.output == denied_output

    reviewed = await _run_tool(
        tmp_path,
        monkeypatch,
        tool_name,
        tool_input,
        permission=PermissionConfig(level="readonly", mode="ask"),
        mcp=mcp,
        review_decision="allow",
    )
    assert reviewed.executed is True
    assert reviewed.done.is_error is False
    assert len(reviewed.reviewed) == 1
    assert reviewed.reviewed[0].tool_name == tool_name
    assert reviewed.reviewed[0].preview == preview


@pytest.mark.parametrize(
    ("tool_name", "tool_input"),
    [
        pytest.param("python", {"description": "Tidy the notes", "code": "..."}, id="python"),
        pytest.param("search_tools", {"query": "issue", "module": "mcp_github"}, id="search-tools"),
    ],
)
async def test_python_and_search_tools_are_allowed_at_readonly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, Any],
) -> None:
    outcome = await _run_tool(
        tmp_path,
        monkeypatch,
        tool_name,
        tool_input,
        permission=PermissionConfig(level="readonly", mode="deny"),
    )

    assert outcome.executed is True
    assert outcome.done.is_error is False
    assert outcome.done.output == "ran"


async def test_permission_hook_denies_without_interactive_review_without_cancelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = await _run_tool(
        tmp_path,
        monkeypatch,
        "bash",
        {"command": "pnpm install"},
        permission=PermissionConfig(level="safe", mode="ask"),
    )

    assert outcome.executed is False
    assert outcome.done.is_error is True
    assert outcome.done.output == "error: permission denied: bash call needs level standard, this agent allows safe"
    assert not any(event.type == "cancelled" for event in outcome.events)
    assert not any(event.type == "error" for event in outcome.events)


async def test_permission_hook_allows_interactive_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = await _run_tool(
        tmp_path,
        monkeypatch,
        "bash",
        {"command": "pnpm install"},
        permission=PermissionConfig(level="safe", mode="ask"),
        review_decision="allow",
    )

    assert outcome.executed is True
    assert outcome.done.is_error is False
    assert outcome.done.output == "ran"
    assert len(outcome.reviewed) == 1
    assert outcome.reviewed[0].preview == "pnpm install"


async def test_permission_hook_distinguishes_user_denial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    @tool
    def probe() -> str:
        """Must not execute after user denial."""
        calls.append("executed")
        return "unexpected"

    async def review(_request: ToolReviewRequest) -> ToolReviewDecision:
        agent.cancel()
        await asyncio.sleep(0)  # Allow asynchronous review cleanup to finish.
        return "deny"

    settings = Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        permission=PermissionConfig(level="safe", mode="ask"),
        config_paths=[],
    )
    hooks = build_permission_hooks(settings, skills=[], review=review)
    agent = Agent(model="test", provider="openai", tools=[probe], hooks=hooks, session_dir=tmp_path, max_turns=1)

    class Adapter:
        async def stream_turn(self, _request: object):
            yield MessageDone(
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call-1", "name": "probe", "input": {}}],
                    "meta": {"stop_reason": "tool_use"},
                }
            )

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _: Adapter())
    events = [event async for event in agent.achat("go")]
    done = next(event for event in events if event.type == "tool_done")
    assert done.output == "error: permission denied by user"
    assert done.is_error is True
    assert events[-1].type == "cancelled"
    assert calls == []
    stored = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
    result = stored[-1]["content"][0]
    assert result["type"] == "tool_result"
    assert result["output"] == "error: permission denied by user"


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "git status --short",
        "git diff -- src/app.py",
        "rg TODO src",
        "find src -name '*.py'",
        "command -v pytest",
        "env",
        "sort -rn counts.txt",
        "uniq -c sorted.txt",
        "uniq input",
        "rg --pretty foo",
        # A pipeline of readonly commands only reads.
        "rg foo | head",
        "git log --oneline | head -20",
        "grep foo a.txt | sort | uniq -c | wc -l",
        "rg 'a|b' src",
        # So does a list of them.
        "ls src && git status",
        "rg foo || rg bar",
        "pwd; ls",
        "cd src && ls",
        "ls && echo done",
        # 2>&1 and redirections to /dev/null write nothing.
        "rg foo 2>&1 | head",
        "git log -5 2>&1",
        "ls missing 2>/dev/null",
        "ls missing 2> /dev/null || echo missing",
        "rg -q foo >/dev/null 2>&1",
        "rg -q foo &>/dev/null && echo found",
        # The one sed form that only prints lines.
        "sed -n '10,20p' app.py",
        "sed -n 5p",
        "git -C ../other status",
        "git remote -v",
        "git grep -n foo",
        "tree -L 2",
        "file --mime-type logo.png",
    ],
)
def test_classifies_common_readonly_bash(command: str) -> None:
    assert _classify_bash(command) == "readonly"


@pytest.mark.parametrize(
    "command",
    [
        "uv run pytest tests",
        "uv run ruff check",
        "pnpm --dir web test",
        "npm run build",
        "python -m pytest",
        "go test ./...",
        "cargo check",
        "just check",
        "uv sync --dev",
        "pnpm install",
        # awk/sed are scripting languages and must not be auto-readonly.
        "awk '{print $1}' file.txt",
        "sed 's/foo/bar/' file.txt",
        # env with arguments runs a command.
        "env sh -c 'rm -rf dist'",
        "env FOO=1 ls",
        "sort -o out.txt in.txt",
        "sort -rno out.txt in.txt",
        "sort --output=out.txt in.txt",
        "sort --out out.txt in.txt",
        # The second operand is the output file.
        "uniq in.txt out.txt",
        "uniq - out.txt",
        # After -- every word is an operand, even one that starts with a dash.
        "uniq -- input -output",
        "rg --pre ./decode foo",
        "rg --pre-glob '*.gz' foo",
        "rg --hostname-bin ./host foo",
        "sort --compress-program=./pack big.txt",
        "tree -o out.txt",
        "tree -ao out.txt",
        "file -C -m magic",
        "sed -n '1p;w out.txt' app.py",
        "sed -n 1p -e 'w out.txt' app.py",
        # Any program can be asked for its version, and -v means verbose to a shell.
        "./tool --version",
        "sh -v",
        # git options before the subcommand can set config that runs a program.
        "git -c core.fsmonitor=./hook status",
        "git --config-env=core.fsmonitor=HOOK status",
        "git -C ../other -c core.pager=./hook log",
        "git diff --output=out.txt",
        "git grep -O./open foo",
        "git grep -nO./open foo",
        "git grep --open-files-in-pager=./open foo",
        "git remote update",
        "git remote prune origin",
        # A list or pipeline takes the highest level of its commands.
        "cd web && pnpm test",
        "uv run pytest 2>&1 | tail -5",
        "rg foo | sort -o out.txt",
        "cat install.sh | sh -v",
    ],
)
def test_classifies_other_bash_as_standard(command: str) -> None:
    assert _classify_bash(command) == "standard"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf dist",
        "git reset --hard HEAD",
        "git push --force",
        "ls\npwd",
        "sleep 1 &",
        "ls && rm -rf dist",
        "ls || rm -rf dist",
        "ls |& head",
        "cd web && pnpm test && rm -rf dist",
        "rg foo |",
        "rg '|' src",
        # Process substitution runs its command.
        "cat <(rm -rf dist)",
        "cat >(tee out.txt)",
        "cat a.txt |> out.txt",
        "echo hi > out.txt",
        "ls 2>&1 > out.txt",
        "ls 2>&1>out.txt",
        "ls 12>&1",
        "ls '2>&1' | head > out.txt",
        "ls 2>/dev/null > out.txt",
        "ls 2>/dev/null>out.txt",
        "ls > /dev/null/out.txt",
        "ls; rm -rf dist",
        # Control flow is not analyzed.
        "for f in *.pyc; do rm $f; done",
        "if true; then rm -rf dist; fi",
        "{ ls; }",
        "ls;",
        "ls &&& pwd",
        "(ls; pwd)",
        "ls & pwd",
        "rg foo $(cat list) | head",
        "sed -i 's/a/b/' file.txt",
        "find . -name x -delete",
        "find . -name x -exec rm {} ;",
        "find . -name x -execdir touch out ;",
        "find . -name x -ok rm {} ;",
        "find . -name x -okdir rm {} ;",
        "find . -fprint /tmp/out",
        "find . -fprint0 /tmp/out",
        "find . -fprintf /tmp/out %p\\n",
        "find . -fls /tmp/out",
    ],
)
def test_classifies_dangerous_or_unanalyzed_bash_as_yolo(command: str) -> None:
    assert _classify_bash(command) == "yolo"
