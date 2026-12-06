"""Tests for which tools an agent built by the CLI runtime has, and how the model reaches them."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mycode import Agent, ToolExecutionResult, ToolSpec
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
_LOCAL = ["read", "write", "edit", "bash", "webfetch"]


def _settings(
    tmp_path: Path,
    *,
    full_codemode: bool = False,
    direct: tuple[str, ...] = (),
    permission: PermissionConfig | None = None,
) -> Settings:
    """Settings with the two servers, those named in ``direct`` as direct ones."""

    return Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        permission=permission or PermissionConfig(),
        full_codemode=full_codemode,
        mcp=McpConfig(
            servers={
                "github": McpServerConfig(command="github-mcp", permission="standard", direct="github" in direct),
                "linear": McpServerConfig(command="linear-mcp", direct="linear" in direct),
            }
        ),
    )


def _parent(tmp_path: Path, **options: Any) -> Agent:
    store = SessionStore(data_dir=tmp_path / "sessions")
    settings = _settings(tmp_path, **options)
    host = LocalAgentHost(store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent")
    return build_agent(
        store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent", agents=host, mcp=_SERVERS
    )


def test_the_model_calls_local_tools_itself_and_mcp_tools_from_code(tmp_path: Path) -> None:
    agent = _parent(tmp_path)

    assert list(agent.tools) == [*_LOCAL, "python", "search_tools", "agent"]
    description = agent.tools["python"].description
    assert "- `mcp_github`: github issues\n- `mcp_linear`: linear issues\n" in description
    assert "get_issue" not in description
    # A tool is called one way: the code has no local tools.
    assert "async def read(" not in description
    assert "Run independent tool calls in parallel." in agent.system


def test_the_model_calls_the_tools_of_a_direct_server_itself(tmp_path: Path) -> None:
    agent = _parent(tmp_path, direct=("github",))

    assert list(agent.tools) == [*_LOCAL, "mcp__github__get_issue", "python", "search_tools", "agent"]
    description = agent.tools["python"].description
    assert "`mcp_linear`" in description
    assert "`mcp_github`" not in description

    # With nothing left to call from code there is no python tool.
    every = _parent(tmp_path, direct=("github", "linear"))
    assert list(every.tools) == [*_LOCAL, "mcp__github__get_issue", "mcp__linear__get_issue", "agent"]


def test_full_code_mode_makes_every_tool_but_agent_a_function(tmp_path: Path) -> None:
    # A direct server is a module too.
    agent = _parent(tmp_path, full_codemode=True, direct=("github",))

    assert list(agent.tools) == ["python", "search_tools", "agent"]
    description = agent.tools["python"].description
    for signature in (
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
    assert "async def agent(" not in description
    assert "Combine related steps into one `python` call." in agent.system


def test_a_child_in_deny_mode_gets_the_servers_its_level_allows(tmp_path: Path) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")
    definition = AgentDefinition(
        name="research", description="d", permission=PermissionConfig(level="standard", mode="deny")
    )

    def child(**options: Any) -> Agent:
        agent, _ = build_child_agent(
            store=store,
            settings=_settings(tmp_path, permission=PermissionConfig(level="standard"), **options),
            resolved_provider=_RESOLVED,
            parent_session_id="parent",
            review=None,
            definition=definition,
            session_id=f"child-{len(options)}",
            description="look around",
            background=False,
            mcp=_SERVERS,
        )
        return agent

    # linear needs yolo, so the child has neither its tools nor its module.
    assert list(child(direct=("github", "linear")).tools) == [*_LOCAL, "mcp__github__get_issue"]

    for agent in (child(), child(full_codemode=True)):
        description = agent.tools["python"].description
        assert "`mcp_github`" in description
        assert "`mcp_linear`" not in description
