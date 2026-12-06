"""Tests for which tools an agent built by the CLI runtime has, and how the model reaches them."""

from __future__ import annotations

from pathlib import Path

from mycode import ToolExecutionResult, ToolSpec
from mycode.models import resolve_model_metadata
from mycode_cli.agents import AgentDefinition
from mycode_cli.config import McpConfig, McpServerConfig, PermissionConfig, ResolvedProvider, Settings
from mycode_cli.mcp import McpServer
from mycode_cli.runtime import LocalAgentHost, build_agent, build_child_agent
from mycode_cli.sessions import SessionStore


def _mcp_server(name: str) -> McpServer:
    spec = ToolSpec(
        name=f"mcp__{name}__get_issue",
        description="Get an issue.",
        input_schema={"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]},
        runner=lambda ctx, args: ToolExecutionResult(output="issue"),
    )
    return McpServer(name=name, description=f"{name} issues", tools=(spec,))


_RESOLVED = ResolvedProvider(
    provider_name="openai",
    provider="openai",
    model="gpt-5.5",
    api_key="k",
    api_base=None,
    metadata=resolve_model_metadata(provider="openai", model="gpt-5.5"),
)
_SERVERS = [_mcp_server("github"), _mcp_server("linear")]
_MCP = McpConfig(
    servers={
        "github": McpServerConfig(command="github-mcp", permission="standard"),
        "linear": McpServerConfig(command="linear-mcp"),
    }
)


def _settings(tmp_path: Path, *, codemode: bool, permission: PermissionConfig | None = None) -> Settings:
    return Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        permission=permission or PermissionConfig(),
        codemode=codemode,
        mcp=_MCP,
    )


def _parent(tmp_path: Path, *, codemode: bool):
    store = SessionStore(data_dir=tmp_path / "sessions")
    settings = _settings(tmp_path, codemode=codemode)
    host = LocalAgentHost(store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent")
    return build_agent(
        store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent", agents=host, mcp=_SERVERS
    )


def test_the_model_calls_every_tool_itself_without_code_mode(tmp_path: Path) -> None:
    agent = _parent(tmp_path, codemode=False)

    assert list(agent.tools) == [
        "read",
        "write",
        "edit",
        "bash",
        "webfetch",
        "mcp__github__get_issue",
        "mcp__linear__get_issue",
        "agent",
    ]
    assert "Issue independent tool calls together" in agent.system


def test_code_mode_declares_python_and_agent_and_makes_the_rest_functions(tmp_path: Path) -> None:
    agent = _parent(tmp_path, codemode=True)

    assert list(agent.tools) == ["python", "agent"]
    description = agent.tools["python"].description
    for signature in (
        "async def read(",
        "async def write(",
        "async def edit(",
        "async def bash(",
        "async def webfetch(",
    ):
        assert signature in description
    # Code reads a file whole: read has no default limit there.
    assert "async def read(path: str, offset: int = 1, limit: int | None = None) -> str:" in description
    # bash takes its signature from the CLI's stub, which tells what a call returns.
    assert "class BashResult(TypedDict):" in description
    assert "- `mcp_github`: github issues\n- `mcp_linear`: linear issues\n" in description
    assert "get_issue" not in description
    assert "async def agent(" not in description
    assert "functions in the code you give the python tool" in agent.system


def test_a_child_in_deny_mode_gets_the_servers_its_level_allows(tmp_path: Path) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")
    definition = AgentDefinition(
        name="research", description="d", permission=PermissionConfig(level="standard", mode="deny")
    )

    def child(codemode: bool):
        agent, _ = build_child_agent(
            store=store,
            settings=_settings(tmp_path, codemode=codemode, permission=PermissionConfig(level="standard")),
            resolved_provider=_RESOLVED,
            parent_session_id="parent",
            review=None,
            definition=definition,
            session_id=f"child-{codemode}",
            description="look around",
            background=False,
            mcp=_SERVERS,
        )
        return agent

    direct = child(codemode=False)
    assert list(direct.tools) == [
        "read",
        "write",
        "edit",
        "bash",
        "webfetch",
        "mcp__github__get_issue",
    ]

    scripted = child(codemode=True)
    assert list(scripted.tools) == ["python"]
    description = scripted.tools["python"].description
    assert "`mcp_github`" in description
    assert "`mcp_linear`" not in description
