"""MCP client tests against the stdio server in tests/mcp_server.py."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel
from typer.testing import CliRunner

from mycode.messages import build_message, text_block, tool_use_block
from mycode.providers import ProviderAdapter
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent, TextDelta
from mycode.tools import ToolContext, ToolExecutionResult, ToolSpec
from mycode_cli import main, mcp
from mycode_cli.config import McpConfig, McpServerConfig, Settings, WebConfig
from mycode_cli.mcp import McpHub, McpServer
from mycode_cli.workspace import CliDeps

SERVER_SCRIPT = str(Path(__file__).with_name("mcp_server.py"))


def stdio(**options: Any) -> McpServerConfig:
    return McpServerConfig(command=sys.executable, args=(SERVER_SCRIPT,), **options)


def settings_for(cwd: Path, **servers: McpServerConfig) -> Settings:
    return Settings(providers={}, cwd=str(cwd), project=str(cwd), mcp=McpConfig(servers=servers))


def context(tmp_path: Path, *, images: bool = True) -> ToolContext[CliDeps]:
    deps = CliDeps(cwd=tmp_path, tool_output_dir=tmp_path / "tool-output", web=WebConfig())
    return ToolContext(deps=deps, supports_image_input=images)


async def call(server: McpServer, tool: str, ctx: ToolContext[CliDeps], **args: object) -> ToolExecutionResult:
    spec = next(spec for spec in server.tools if spec.name == f"mcp__{server.name}__{tool}")
    return await spec.execute(ctx, args)


@pytest.fixture(autouse=True)
def mycode_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("MYCODE_HOME", str(home))
    return home


@pytest.fixture
async def hub() -> AsyncIterator[McpHub]:
    hub = McpHub()
    yield hub
    await hub.aclose()


async def test_converts_the_server_tools(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, test=stdio(description="Test tools")))

    assert server.name == "test"
    assert server.description == "Test tools"
    specs = {spec.name: spec for spec in server.tools}
    # get-item_v2 collides with get-item.v2 once sanitized; the 60-character name is too long.
    assert list(specs) == [
        "mcp__test__add",
        "mcp__test__echo",
        "mcp__test__fail",
        "mcp__test__picture",
        "mcp__test__lines",
        "mcp__test__environment",
        "mcp__test__crash",
        "mcp__test__get-item_v2",
        "mcp__test__get_item_v2",
        "mcp__test__class",
    ]

    add = specs["mcp__test__add"]
    assert add.description == "Add two integers."
    assert add.input_schema["type"] == "object"
    assert set(add.input_schema["properties"]) == {"a", "b"}
    assert add.output_schema is not None
    assert add.output_schema["properties"] == {"total": {"type": "integer"}}
    assert add.parallel_safe
    assert specs["mcp__test__echo"].output_schema is None
    assert not specs["mcp__test__echo"].parallel_safe
    assert specs["mcp__test__fail"].input_schema["properties"] == {}


async def test_text_structured_and_error_calls(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, test=stdio()))
    ctx = context(tmp_path)

    assert await call(server, "echo", ctx, text="hello") == ToolExecutionResult(output="hello", value="hello")

    added = await call(server, "add", ctx, a=2, b=3)
    assert added.value == {"total": 5}
    assert json.loads(added.output) == {"total": 5}
    assert not added.is_error

    failed = await call(server, "fail", ctx)
    assert failed.is_error
    assert failed.value is None
    assert "this tool always fails" in failed.output


async def test_image_results_follow_the_model_image_support(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, test=stdio()))

    shown = await call(server, "picture", context(tmp_path, images=True))
    assert shown.output == "a picture"
    assert shown.content is not None
    text, image = shown.content
    assert text == {"type": "text", "text": "a picture"}
    assert image["type"] == "image"
    assert image.get("mime_type") == "image/png"

    omitted = await call(server, "picture", context(tmp_path, images=False))
    assert omitted.content is None
    assert omitted.output.startswith("a picture\n\n[An image was omitted")
    assert omitted.value == "a picture"


async def test_large_text_is_cut_for_the_model_and_whole_for_code(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, test=stdio()))

    result = await call(server, "lines", context(tmp_path), count=3000)

    assert "line 1999" in result.output
    assert "line 2000" not in result.output
    [saved] = (tmp_path / "tool-output").iterdir()
    assert f"Full output: {saved}" in result.output
    assert saved.read_text(encoding="utf-8").splitlines()[-1] == "line 2999"
    assert len(result.value.splitlines()) == 3000
    assert result.value.splitlines()[-1] == "line 2999"


@pytest.mark.parametrize(
    ("token", "expected"),
    [pytest.param("${TEST_MCP_SECRET}", "s3cret", id="reference"), pytest.param("plain", "plain", id="literal")],
)
async def test_stdio_server_runs_in_the_workspace_with_configured_env(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch, token: str, expected: str
) -> None:
    monkeypatch.setenv("TEST_MCP_SECRET", "s3cret")
    config = stdio(env={"MCP_TEST_TOKEN": token})

    [server] = await hub.servers(settings_for(tmp_path, test=config))

    result = await call(server, "environment", context(tmp_path))
    assert result.output == f"{tmp_path.resolve()} {expected}"


async def test_unset_env_reference_fails_the_server(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv("TEST_MCP_UNSET", raising=False)
    config = stdio(env={"MCP_TEST_TOKEN": "${TEST_MCP_UNSET}"})

    with caplog.at_level(logging.WARNING, logger="mycode_cli.mcp"):
        assert await hub.servers(settings_for(tmp_path, test=config)) == []
    assert (
        "MCP server 'test' is unavailable: "
        "missing env var 'TEST_MCP_UNSET' referenced by mcp.servers.test.env.MCP_TEST_TOKEN"
    ) in caplog.messages


async def test_failing_server_is_left_out_and_retried_only_after_a_while(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = 100.0
    monkeypatch.setattr(mcp, "monotonic", lambda: now)
    starts = tmp_path / "starts.txt"
    # Records each start, then exits before the handshake.
    broken = McpServerConfig(command=sys.executable, args=("-c", f"open({str(starts)!r}, 'a').write('x')"))
    settings = settings_for(
        tmp_path, broken=broken, missing=McpServerConfig(command="no-such-mcp-server"), test=stdio()
    )

    with caplog.at_level(logging.WARNING, logger="mycode_cli.mcp"):
        servers = await hub.servers(settings)
    assert [server.name for server in servers] == ["test"]
    assert any(message.startswith("MCP server 'broken' is unavailable:") for message in caplog.messages)
    assert any(
        message.startswith("MCP server 'missing' is unavailable:") and "no-such-mcp-server" in message
        for message in caplog.messages
    )

    now += 59
    await hub.servers(settings)
    assert starts.read_text() == "x"

    now += 1
    await hub.servers(settings)
    assert starts.read_text() == "xx"


async def test_server_that_never_answers_times_out(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(mcp, "CONNECT_TIMEOUT_SECONDS", 1)
    silent = McpServerConfig(command=sys.executable, args=("-c", "import time; time.sleep(60)"))

    with caplog.at_level(logging.WARNING, logger="mycode_cli.mcp"):
        assert await hub.servers(settings_for(tmp_path, silent=silent)) == []
    assert "MCP server 'silent' is unavailable: no response within 1s" in caplog.messages


async def test_connections_are_shared_by_config_and_workspace(tmp_path: Path, hub: McpHub, mycode_home: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    log = mycode_home / "logs" / "mcp-test.log"

    [_] = await hub.servers(settings_for(tmp_path, test=stdio()))
    assert log.read_text(encoding="utf-8").count("test server starting") == 1

    [_] = await hub.servers(settings_for(tmp_path, test=stdio()))
    assert log.read_text(encoding="utf-8").count("test server starting") == 1

    [_] = await hub.servers(settings_for(other, test=stdio()))
    assert log.read_text(encoding="utf-8").count("test server starting") == 2

    [_] = await hub.servers(settings_for(tmp_path, test=stdio(timeout=10)))
    assert log.read_text(encoding="utf-8").count("test server starting") == 3


async def test_a_server_that_exits_is_reconnected(tmp_path: Path, hub: McpHub) -> None:
    settings = settings_for(tmp_path, test=stdio())
    [server] = await hub.servers(settings)
    ctx = context(tmp_path)

    crashed = await call(server, "crash", ctx)
    assert crashed.is_error
    assert (await call(server, "echo", ctx, text="hi")).output == "error: MCP server 'test' is not connected"

    [replacement] = await hub.servers(settings)
    assert (await call(replacement, "echo", ctx, text="hi")).output == "hi"


async def test_aclose_closes_the_connections(tmp_path: Path) -> None:
    hub = McpHub()
    [server] = await hub.servers(settings_for(tmp_path, test=stdio()))

    await hub.aclose()

    result = await call(server, "echo", context(tmp_path), text="hi")
    assert result == ToolExecutionResult(output="error: MCP server 'test' is not connected", is_error=True)
    assert await hub.servers(settings_for(tmp_path, test=stdio())) == []


def test_a_cli_command_keeps_its_servers_connected_until_it_ends(
    tmp_path: Path,
    mycode_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    mycode_home.mkdir(parents=True, exist_ok=True)
    (mycode_home / "config.json").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        "test": {"command": sys.executable, "args": [SERVER_SCRIPT], "direct": True},
                        "gone": {"command": "no-such-command"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    class _FakeProvider(ProviderAdapter):
        provider_id = "openai"
        label = "Fake OpenAI"

        def __init__(self) -> None:
            self.tool_names: list[str] = []
            self._called = False

        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            if not self._called:
                self._called = True
                self.tool_names = [tool["name"] for tool in request.tools]
                block = tool_use_block(tool_id="call_1", name="mcp__test__echo", input={"text": "hi"})
                yield MessageDone(build_message("assistant", [block], meta={"stop_reason": "tool_use"}))
                return
            result_block = request.messages[-1]["content"][0]
            reply = f"echoed: {result_block['output']}" if result_block["type"] == "tool_result" else "unexpected"
            yield TextDelta(reply)
            yield MessageDone(build_message("assistant", [text_block(reply)], meta={"stop_reason": "stop"}))

    fake_provider = _FakeProvider()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: fake_provider)

    echo_spec: ToolSpec | None = None
    real_build_agent = main.build_agent
    real_aclose = McpHub.aclose
    disconnected_on_aclose: list[ToolExecutionResult] = []

    def capture_agent(*args: Any, **kwargs: Any) -> Any:
        nonlocal echo_spec
        agent = real_build_agent(*args, **kwargs)
        echo_spec = agent.tools["mcp__test__echo"]
        return agent

    async def spy_aclose(self: McpHub) -> None:
        await real_aclose(self)
        if echo_spec is not None:
            disconnected_on_aclose.append(await echo_spec.execute(context(workspace), {"text": "hi"}))

    monkeypatch.setattr(main, "build_agent", capture_agent)
    monkeypatch.setattr(McpHub, "aclose", spy_aclose)

    with caplog.at_level(logging.WARNING, logger="mycode_cli.mcp"):
        result = CliRunner().invoke(main.app, ["run", "--provider", "openai", "--permission", "yolo", "go"], input="")

    assert result.exit_code == 0, result.output
    assert result.stdout == "echoed: hi\n"
    assert "mcp__test__echo" in fake_provider.tool_names
    assert not any(name.startswith("mcp__gone__") for name in fake_provider.tool_names)
    assert any(message.startswith("MCP server 'gone' is unavailable:") for message in caplog.messages)
    assert disconnected_on_aclose == [
        ToolExecutionResult(output="error: MCP server 'test' is not connected", is_error=True)
    ]


async def test_module_names_are_python_identifiers(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, **{"my-tools": stdio()}))

    module = server.module()

    assert module.name == "mcp_my_tools"
    assert module.description == "Test Server"
    assert {name: spec.name for name, spec in module.tools.items()} == {
        "add": "mcp__my-tools__add",
        "echo": "mcp__my-tools__echo",
        "fail": "mcp__my-tools__fail",
        "picture": "mcp__my-tools__picture",
        "lines": "mcp__my-tools__lines",
        "environment": "mcp__my-tools__environment",
        "crash": "mcp__my-tools__crash",
        "get_item_v2": "mcp__my-tools__get-item_v2",
        "get_item_v2_2": "mcp__my-tools__get_item_v2",
        "class_": "mcp__my-tools__class",
    }


class _NestedFilter(BaseModel):
    tags: list[str]
    metadata: dict[str, dict[str, str]]


class _NestedReply(BaseModel):
    count: int
    nested: _NestedFilter


async def test_streamable_http_server_connects_and_runs_tools(tmp_path: Path, hub: McpHub) -> None:
    remote = MCPServer(name="remote-http", title="Remote HTTP Server", version="1.0.0")

    @remote.tool(description="Echo text over HTTP.", structured_output=False)
    def echo(text: str) -> str:
        return text

    @remote.tool(description="Accept and return a nested schema.")
    def inspect_nested(payload: _NestedFilter) -> _NestedReply:
        return _NestedReply(count=len(payload.tags), nested=payload)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.setblocking(False)
    port = sock.getsockname()[1]

    app = remote.streamable_http_app(host="127.0.0.1")
    started = asyncio.Event()

    class _Server(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets=sockets)
            started.set()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    http_server = _Server(config)
    serve_task = asyncio.create_task(http_server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5.0):
            await started.wait()

        url = f"http://127.0.0.1:{port}/mcp"
        [server] = await hub.servers(settings_for(tmp_path, remote=McpServerConfig(url=url)))
        assert server.name == "remote"
        assert server.description == "Remote HTTP Server"
        assert {spec.name for spec in server.tools} == {"mcp__remote__echo", "mcp__remote__inspect_nested"}

        ctx = context(tmp_path)
        assert await call(server, "echo", ctx, text="over-http") == ToolExecutionResult(
            output="over-http", value="over-http"
        )
        nested = await call(
            server,
            "inspect_nested",
            ctx,
            payload={"tags": ["a", "b"], "metadata": {"section": {"owner": "cli"}}},
        )
        assert not nested.is_error
        assert nested.value == {
            "count": 2,
            "nested": {"tags": ["a", "b"], "metadata": {"section": {"owner": "cli"}}},
        }
    finally:
        await hub.aclose()
        http_server.should_exit = True
        await serve_task
        sock.close()
