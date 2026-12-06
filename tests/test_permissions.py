"""Tests for CLI permission classification and hooks."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from mycode import Agent, SessionStore, ToolHookContext, tool
from mycode.providers.base import MessageDone
from mycode.tools import ToolExecutionResult, ToolSpec
from mycode_cli.config import McpConfig, McpServerConfig, PermissionConfig, Settings, WebConfig
from mycode_cli.permissions import (
    PERMISSION_DENIED_BY_USER_OUTPUT,
    PERMISSION_DENIED_OUTPUT,
    ToolReviewDecision,
    ToolReviewRequest,
    build_permission_hooks,
    classify_tool,
    narrow_permission,
    permission_decision,
    usable_tools,
)
from mycode_cli.tools import DEFAULT_TOOLS
from mycode_cli.web_tools import build_web_tools
from mycode_cli.workspace import CliDeps

_SPEC = ToolSpec(
    name="test",
    description="Test tool.",
    input_schema={"type": "object", "properties": {}, "additionalProperties": True},
    runner=lambda _ctx, _args: ToolExecutionResult(output="ok"),
)


def _ctx(name: str, tool_input: dict[str, object], *, cwd: Path | None = None) -> ToolHookContext[CliDeps]:
    cwd = cwd or Path("/tmp")
    return ToolHookContext(
        session_id="s",
        deps=CliDeps(cwd=cwd, tool_output_dir=cwd / "tool-output", web=WebConfig()),
        provider="openai",
        model="gpt-5.5",
        tool_call_id="call-1",
        tool_name=name,
        tool_input=tool_input,
        tool=_SPEC,
    )


def _settings(tmp_path: Path, *, permission: PermissionConfig | None = None) -> Settings:
    return Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        permission=permission or PermissionConfig(),
        config_paths=[],
    )


def test_permission_decision_uses_level_then_mode() -> None:
    assert permission_decision(PermissionConfig(level="safe", mode="ask"), "readonly") == "allow"
    assert permission_decision(PermissionConfig(level="safe", mode="ask"), "safe") == "allow"
    assert permission_decision(PermissionConfig(level="safe", mode="ask"), "standard") == "ask"
    assert permission_decision(PermissionConfig(level="safe", mode="deny"), "standard") == "deny"
    assert permission_decision(PermissionConfig(level="yolo", mode="deny"), "yolo") == "allow"


@pytest.mark.parametrize(
    ("parent", "limit", "expected"),
    [
        (PermissionConfig("standard", "ask"), PermissionConfig("readonly", "ask"), PermissionConfig("readonly", "ask")),
        (PermissionConfig("safe", "ask"), PermissionConfig("yolo", "ask"), PermissionConfig("safe", "ask")),
        (PermissionConfig("yolo", "ask"), PermissionConfig("yolo", "deny"), PermissionConfig("yolo", "deny")),
        (
            PermissionConfig("readonly", "deny"),
            PermissionConfig("standard", "ask"),
            PermissionConfig("readonly", "deny"),
        ),
    ],
)
def test_narrow_permission_never_widens(
    parent: PermissionConfig, limit: PermissionConfig, expected: PermissionConfig
) -> None:
    assert narrow_permission(parent, limit) == expected


@pytest.mark.parametrize(
    ("permission", "names"),
    [
        (PermissionConfig("readonly", "ask"), ["read", "write", "edit", "bash", "webfetch", "websearch", "test"]),
        (PermissionConfig("readonly", "deny"), ["read", "bash"]),
        (PermissionConfig("safe", "deny"), ["read", "write", "edit", "bash"]),
        (PermissionConfig("standard", "deny"), ["read", "write", "edit", "bash", "webfetch", "websearch"]),
        (PermissionConfig("yolo", "deny"), ["read", "write", "edit", "bash", "webfetch", "websearch", "test"]),
    ],
)
def test_usable_tools_drop_tools_every_call_of_which_is_denied(permission: PermissionConfig, names: list[str]) -> None:
    tools = [*DEFAULT_TOOLS, *build_web_tools(WebConfig(search="exa")), _SPEC]

    assert [spec.name for spec in usable_tools(tools, permission, McpConfig())] == names


def test_classifies_structured_tools_by_cwd_and_skill_paths(tmp_path: Path) -> None:
    skill_dir = tmp_path.parent / "skills" / "demo"
    skill_dir.mkdir(parents=True)

    assert (
        classify_tool(
            _ctx("read", {"path": str(tmp_path / "tool-output" / "webfetch-call.md")}, cwd=tmp_path),
            project=str(tmp_path),
            skill_roots=[skill_dir],
            mcp=McpConfig(),
        ).tier
        == "readonly"
    )
    assert (
        classify_tool(
            _ctx("read", {"path": "src/app.py"}, cwd=tmp_path),
            project=str(tmp_path),
            skill_roots=[skill_dir],
            mcp=McpConfig(),
        ).tier
        == "readonly"
    )
    assert (
        classify_tool(
            _ctx("write", {"path": "src/app.py"}, cwd=tmp_path),
            project=str(tmp_path),
            skill_roots=[skill_dir],
            mcp=McpConfig(),
        ).tier
        == "safe"
    )
    assert (
        classify_tool(
            _ctx("read", {"path": str(skill_dir / "SKILL.md")}, cwd=tmp_path),
            project=str(tmp_path),
            skill_roots=[skill_dir],
            mcp=McpConfig(),
        ).tier
        == "readonly"
    )
    assert (
        classify_tool(
            _ctx("edit", {"path": str(tmp_path.parent / "outside.py")}, cwd=tmp_path),
            project=str(tmp_path),
            skill_roots=[skill_dir],
            mcp=McpConfig(),
        ).tier
        == "yolo"
    )


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [("webfetch", "url", "https://example.test"), ("websearch", "query", "python docs")],
)
def test_classifies_web_tools_as_standard_with_useful_preview(
    name: str,
    field: str,
    value: str,
    tmp_path: Path,
) -> None:
    check = classify_tool(
        _ctx(name, {field: value}, cwd=tmp_path),
        project=str(tmp_path),
        skill_roots=[],
        mcp=McpConfig(),
    )

    assert check == ("standard", value)


def test_classifies_structured_tools_inside_project_as_local(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    cwd = project / "apps" / "api"
    cwd.mkdir(parents=True)

    check = classify_tool(
        _ctx("edit", {"path": str(project / "README.md")}, cwd=cwd),
        project=str(project),
        skill_roots=[],
        mcp=McpConfig(),
    )

    assert check.tier == "safe"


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
def test_classifies_common_readonly_bash(command: str, tmp_path: Path) -> None:
    check = classify_tool(
        _ctx("bash", {"command": command}, cwd=tmp_path), project=str(tmp_path), skill_roots=[], mcp=McpConfig()
    )
    assert check.tier == "readonly"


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
def test_classifies_other_bash_as_standard(command: str, tmp_path: Path) -> None:
    check = classify_tool(
        _ctx("bash", {"command": command}, cwd=tmp_path), project=str(tmp_path), skill_roots=[], mcp=McpConfig()
    )
    assert check.tier == "standard"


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
def test_classifies_dangerous_or_unanalyzed_bash_as_yolo(command: str, tmp_path: Path) -> None:
    check = classify_tool(
        _ctx("bash", {"command": command}, cwd=tmp_path), project=str(tmp_path), skill_roots=[], mcp=McpConfig()
    )
    assert check.tier == "yolo"


def test_agent_tool_is_safe_with_its_description_as_preview(tmp_path: Path) -> None:
    check = classify_tool(
        _ctx("agent", {"description": "Find the config loader", "prompt": "..."}, cwd=tmp_path),
        project=str(tmp_path),
        skill_roots=[],
        mcp=McpConfig(),
    )
    assert check == ("safe", "Find the config loader")


def test_background_bash_keeps_its_level_and_marks_the_preview(tmp_path: Path) -> None:
    check = classify_tool(
        _ctx("bash", {"command": "pytest -q", "background": True}, cwd=tmp_path),
        project=str(tmp_path),
        skill_roots=[],
        mcp=McpConfig(),
    )
    assert check.tier == "standard"
    assert check.preview == "pytest -q (background)"


@pytest.mark.asyncio
async def test_permission_hook_denies_without_interactive_review_without_cancelling(tmp_path: Path) -> None:
    hooks = build_permission_hooks(
        _settings(tmp_path, permission=PermissionConfig(level="safe", mode="ask")),
        skills=[],
    )
    result = await hooks._run_before_tool(_ctx("bash", {"command": "pnpm install"}), lambda: None)

    assert result == ToolExecutionResult(
        output=f"{PERMISSION_DENIED_OUTPUT}: bash call needs level standard, this agent allows safe", is_error=True
    )


@pytest.mark.asyncio
async def test_permission_hook_allows_interactive_approval(tmp_path: Path) -> None:
    reviewed: list[ToolReviewRequest] = []

    async def review(request: ToolReviewRequest) -> ToolReviewDecision:
        reviewed.append(request)
        return "allow"

    hooks = build_permission_hooks(
        _settings(tmp_path, permission=PermissionConfig(level="safe", mode="ask")),
        skills=[],
        review=review,
    )
    result = await hooks._run_before_tool(_ctx("bash", {"command": "pnpm install"}), lambda: None)

    assert result is None
    assert reviewed[0].preview == "pnpm install"


@pytest.mark.asyncio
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

    hooks = build_permission_hooks(
        _settings(tmp_path, permission=PermissionConfig(level="safe", mode="ask")),
        skills=[],
        review=review,
    )
    agent = Agent(model="test", provider="openai", tools=[probe], hooks=hooks, session_dir=tmp_path, max_turns=1)

    class Adapter:
        async def stream_turn(self, _request):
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
    assert done.output == PERMISSION_DENIED_BY_USER_OUTPUT
    assert done.is_error is True
    assert events[-1].type == "cancelled"
    assert calls == []
    stored = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
    result = stored[-1]["content"][0]
    assert result["type"] == "tool_result"
    assert result["output"] == PERMISSION_DENIED_BY_USER_OUTPUT


def test_python_is_readonly_and_mcp_tools_take_their_server_level(tmp_path: Path) -> None:
    mcp = McpConfig(servers={"github": McpServerConfig(command="gh-mcp", permission="standard")})

    def classify(name: str, tool_input: dict[str, object]):
        return classify_tool(_ctx(name, tool_input, cwd=tmp_path), project=str(tmp_path), skill_roots=[], mcp=mcp)

    assert classify("python", {"description": "Tidy the notes", "code": "..."}) == ("readonly", "Tidy the notes")
    assert classify("search_tools", {"query": "issue", "module": "mcp_github"}) == ("readonly", "issue")
    assert classify("mcp__github__get_issue", {"number": 7, "with": {"comments": False, "labels": ["a"]}}) == (
        "standard",
        '{"number": 7, "with": {"comments": false, "labels": ["a"]}}',
    )
    assert classify("mcp__github__list_issues", {}).preview == ""
    assert classify("mcp__other__get_issue", {}).tier == "yolo"

    specs = [
        ToolSpec(name=name, description="x", input_schema={}, runner=_SPEC.runner)
        for name in ("python", "mcp__github__get_issue", "mcp__other__get_issue")
    ]
    assert [spec.name for spec in usable_tools(specs, PermissionConfig("standard", "deny"), mcp)] == [
        "python",
        "mcp__github__get_issue",
    ]
