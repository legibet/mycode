"""MCP client tests against the stdio server in tests/mcp_server.py."""

from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from mycode.tools import ToolContext, ToolExecutionResult
from mycode_cli import mcp
from mycode_cli.config import McpConfig, McpServerConfig, Settings, WebConfig
from mycode_cli.main import _mcp_servers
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
    result = spec.runner(ctx, args)
    assert not isinstance(result, ToolExecutionResult)
    return await result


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
    assert add.output_schema["properties"] == {"total": {"title": "Total", "type": "integer"}}
    assert add.parallel_safe
    assert specs["mcp__test__echo"].output_schema is None
    assert not specs["mcp__test__echo"].parallel_safe
    assert specs["mcp__test__fail"].input_schema["properties"] == {}


async def test_description_defaults_to_the_server_title(tmp_path: Path, hub: McpHub) -> None:
    [server] = await hub.servers(settings_for(tmp_path, test=stdio()))

    assert server.description == "Test Server"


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
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TEST_MCP_UNSET", raising=False)
    config = stdio(env={"MCP_TEST_TOKEN": "${TEST_MCP_UNSET}"})

    assert await hub.servers(settings_for(tmp_path, test=config)) == []
    assert hub.failures == {
        "test": "missing env var 'TEST_MCP_UNSET' referenced by mcp.servers.test.env.MCP_TEST_TOKEN"
    }


async def test_failing_server_is_left_out_and_retried_only_after_a_while(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(mcp, "monotonic", lambda: now)
    starts = tmp_path / "starts.txt"
    # Records each start, then exits before the handshake.
    broken = McpServerConfig(command=sys.executable, args=("-c", f"open({str(starts)!r}, 'a').write('x')"))
    settings = settings_for(
        tmp_path, broken=broken, missing=McpServerConfig(command="no-such-mcp-server"), test=stdio()
    )

    servers = await hub.servers(settings)
    assert [server.name for server in servers] == ["test"]
    assert set(hub.failures) == {"broken", "missing"}
    assert "no-such-mcp-server" in hub.failures["missing"]

    now += 59
    await hub.servers(settings)
    assert starts.read_text() == "x"

    now += 1
    await hub.servers(settings)
    assert starts.read_text() == "xx"


async def test_server_that_never_answers_times_out(
    tmp_path: Path, hub: McpHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp, "CONNECT_TIMEOUT_SECONDS", 1)
    silent = McpServerConfig(command=sys.executable, args=("-c", "import time; time.sleep(60)"))

    assert await hub.servers(settings_for(tmp_path, silent=silent)) == []
    assert hub.failures == {"silent": "no response within 1s"}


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


async def test_a_cli_command_keeps_its_servers_connected_until_it_ends(tmp_path: Path) -> None:
    ctx = context(tmp_path)

    async with _mcp_servers(settings_for(tmp_path)) as none:
        assert list(none) == []
    async with _mcp_servers(settings_for(tmp_path, test=stdio(), gone=McpServerConfig(command="no-such-command"))) as [
        server
    ]:
        assert server.name == "test"
        assert (await call(server, "echo", ctx, text="hi")).output == "hi"

    assert (await call(server, "echo", ctx, text="hi")).is_error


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
