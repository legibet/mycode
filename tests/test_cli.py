"""Tests for the CLI entrypoint: non-interactive runs, session selection, commands, and startup imports."""

from __future__ import annotations

import asyncio
import itertools
import json
import subprocess
import sys
import textwrap
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import click
import pytest
import uvicorn
from typer.testing import CliRunner

from mycode import ErrorEvent, ReasoningEvent, TextEvent, ToolDoneEvent, ToolStartEvent, UsageEvent
from mycode.messages import build_message, text_block
from mycode.providers import ProviderAdapter, get_provider_adapter, list_env_discoverable_providers
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent, TextDelta
from mycode_cli.main import app, run_noninteractive
from mycode_cli.sessions import SessionStore

_TOOL_CALL = {"type": "tool_use", "id": "call-1", "name": "bash", "input": {"command": "rm -rf build"}}


class _BaseAgent:
    session_id = "session"
    model = "test-model"
    reasoning_effort = None


class _FakeAgent(_BaseAgent):
    async def achat(self, message: str, *, on_persist=None):
        if on_persist:
            await on_persist({"role": "user", "content": [{"type": "text", "text": message}]})
            await on_persist(
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Persisted final answer"}],
                }
            )
        yield ReasoningEvent(delta="Hidden reasoning")
        yield TextEvent(delta="Streamed answer should stay hidden")
        yield UsageEvent(
            context_tokens=10,
            turn_usage={"input_tokens": 8, "output_tokens": 2},
            turn_cost={"total": 0.01},
            turn_duration_ms=5,
        )


class _ErrorAgent(_BaseAgent):
    async def achat(self, message: str, *, on_persist=None):
        yield ErrorEvent(message="provider error")


class _PermissionDeniedAgent(_BaseAgent):
    def __init__(self, output: str) -> None:
        self.output = output

    async def achat(self, message: str, *, on_persist=None):
        yield ToolStartEvent(tool_call=cast(Any, _TOOL_CALL))
        yield ToolDoneEvent(tool_use_id="call-1", output=self.output, is_error=True)


class _PermissionDeniedThenReplyAgent(_BaseAgent):
    async def achat(self, message: str, *, on_persist=None):
        yield ToolStartEvent(tool_call=cast(Any, _TOOL_CALL))
        yield ToolDoneEvent(tool_use_id="call-1", output="error: permission denied", is_error=True)
        if on_persist:
            await on_persist(
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "Permission was denied. Use --permission standard."}],
                }
            )


class _SubagentAgent(_BaseAgent):
    async def achat(self, message: str, *, on_persist=None):
        call = {"type": "tool_use", "id": "call-a", "name": "agent", "input": {}}
        yield ToolStartEvent(tool_call=cast(Any, call))
        yield ToolDoneEvent(
            tool_use_id="call-a",
            output="done",
            is_error=False,
            metadata={"usage": {"input_tokens": 100, "output_tokens": 10}, "cost": {"total": 0.05}},
        )
        if on_persist:
            await on_persist({"role": "assistant", "content": [{"type": "text", "text": "Done"}]})
        yield UsageEvent(
            context_tokens=10,
            turn_usage={"input_tokens": 8, "output_tokens": 2},
            turn_cost={"total": 0.01},
            turn_duration_ms=5,
        )


class _NestedDenialAgent(_BaseAgent):
    """A python call whose code makes a call that is denied."""

    async def achat(self, message: str, *, on_persist=None):
        python = {"type": "tool_use", "id": "p1", "name": "python", "input": {"description": "Clean", "code": "x"}}
        yield ToolStartEvent(tool_call=cast(Any, python))
        yield ToolStartEvent(tool_call=cast(Any, {**_TOOL_CALL, "id": "p1/1"}), parent_tool_use_id="p1")
        yield ToolDoneEvent(
            tool_use_id="p1/1", output="error: permission denied by user", is_error=True, parent_tool_use_id="p1"
        )
        yield ToolDoneEvent(tool_use_id="p1", output="RuntimeError: denied", is_error=True)


class _FakeProviderAdapter(ProviderAdapter):
    provider_id = "openai"
    label = "Fake OpenAI"

    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.requests: list[ProviderRequest] = []

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        self.requests.append(replace(request, messages=list(request.messages)))
        yield TextDelta(self.reply)
        yield MessageDone(
            build_message(
                "assistant",
                [text_block(self.reply)],
                meta={"stop_reason": "stop"},
            )
        )


@dataclass(frozen=True)
class _CliEnv:
    workspace: Path
    store: SessionStore
    provider: _FakeProviderAdapter


@pytest.fixture
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _CliEnv:
    home = tmp_path / "home"
    mycode_home = home / ".mycode"
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    mycode_home.mkdir(parents=True)
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCODE_HOME", str(mycode_home))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    provider = _FakeProviderAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: provider)
    return _CliEnv(workspace=workspace, store=SessionStore(data_dir=mycode_home / "sessions"), provider=provider)


def _settings(tmp_path: Path) -> Any:
    return SimpleNamespace(cwd=str(tmp_path), permission=SimpleNamespace(level="safe"))


async def _run(agent: Any, tmp_path: Path, output_format: Any = "text") -> int:
    return await run_noninteractive(
        agent,
        "hello",
        store=SessionStore(tmp_path),
        settings=_settings(tmp_path),
        provider_name="test",
        output_format=output_format,
    )


class TestRunNoninteractive:
    async def test_prints_only_final_reply(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        code = await _run(_FakeAgent(), tmp_path)

        captured = capsys.readouterr()
        assert code == 0
        assert captured.out == "Persisted final answer\n"
        assert captured.err == ""

    async def test_prints_errors_to_stderr(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        code = await _run(_ErrorAgent(), tmp_path)

        captured = capsys.readouterr()
        assert code == 1
        assert captured.out == ""
        assert captured.err == "provider error\n"

    @pytest.mark.parametrize(
        "output",
        [
            "error: permission denied: bash call needs level yolo, this agent allows safe",
            "error: permission denied by user",
        ],
    )
    async def test_prints_permission_denials_to_stderr(
        self, output: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await _run(_PermissionDeniedAgent(output), tmp_path)

        captured = capsys.readouterr()
        assert code == 1
        assert captured.out == ""
        assert captured.err == f"{output}\n"

    async def test_prints_final_reply_after_permission_denial(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await _run(_PermissionDeniedThenReplyAgent(), tmp_path)

        captured = capsys.readouterr()
        assert code == 1
        assert captured.out == "Permission was denied. Use --permission standard.\n"
        assert captured.err == ""

    async def test_jsonl_streams_init_events_and_result(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await _run(_FakeAgent(), tmp_path, "jsonl")

        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert code == 0
        assert [record["type"] for record in records] == ["init", "reasoning", "text", "usage", "result"]
        assert records[0]["session_id"] == "session"
        result = records[-1]
        assert result["is_error"] is False
        assert result["result"] == "Persisted final answer"
        assert result["usage"] == {"input_tokens": 8, "output_tokens": 2}
        assert result["cost"] == {"total": 0.01}

    async def test_jsonl_keeps_the_parent_of_nested_calls_and_reports_their_denials(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await _run(_NestedDenialAgent(), tmp_path, "jsonl")

        records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        assert code == 1
        tool_records = [record for record in records if record["type"].startswith("tool_")]
        assert [record.get("parent_tool_use_id") for record in tool_records] == [None, "p1", "p1", None]
        assert records[-1]["permission_denials"] == [
            {"tool_use_id": "p1/1", "name": "bash", "input": {"command": "rm -rf build"}}
        ]

    async def test_json_usage_and_cost_include_subagents(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = await _run(_SubagentAgent(), tmp_path, "json")

        result = json.loads(capsys.readouterr().out)
        assert code == 0
        assert result["usage"] == {"input_tokens": 108, "output_tokens": 12}
        assert result["cost"] == {"total": pytest.approx(0.06)}

    async def test_json_reports_permission_denials(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        code = await _run(_PermissionDeniedThenReplyAgent(), tmp_path, "json")

        (line,) = capsys.readouterr().out.splitlines()
        result = json.loads(line)
        assert code == 1
        assert result["is_error"] is True
        assert result["error"] == "error: permission denied"
        assert result["result"] == "Permission was denied. Use --permission standard."
        assert result["permission_denials"] == [
            {"tool_use_id": "call-1", "name": "bash", "input": {"command": "rm -rf build"}}
        ]

    async def test_json_reports_session_write_failures(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        class _ReadOnlyStore:
            async def record_user_turn(self, *args: Any, **kwargs: Any) -> None:
                raise OSError("Read-only file system")

        code = await run_noninteractive(
            cast(Any, _FakeAgent()),
            "hello",
            store=cast(Any, _ReadOnlyStore()),
            settings=_settings(tmp_path),
            provider_name="test",
            output_format="json",
        )

        result = json.loads(capsys.readouterr().out)
        assert code == 1
        assert result["is_error"] is True
        assert result["error"] == "Read-only file system"
        assert result["session_id"] == "session"


class TestRunSessionSelection:
    def test_defaults_to_new_session(self, cli_env: _CliEnv) -> None:
        asyncio.run(cli_env.store.create_session("existing", cwd=str(cli_env.workspace)))

        result = CliRunner().invoke(app, ["run", "--format", "json", "hello"], input="")

        assert result.exit_code == 0, result.output
        record = json.loads(result.stdout)
        session_id = record["session_id"]
        assert session_id
        assert session_id != "existing"
        assert asyncio.run(cli_env.store.load_metadata(session_id)) is not None
        assert [request.session_id for request in cli_env.provider.requests] == [session_id]

    def test_continue_reuses_latest_session(self, cli_env: _CliEnv, monkeypatch: pytest.MonkeyPatch) -> None:
        ticks = itertools.count(1)
        monkeypatch.setattr("mycode_cli.sessions._now", lambda: f"2026-01-01T00:00:{next(ticks):02d}+00:00")
        asyncio.run(cli_env.store.create_session("first", cwd=str(cli_env.workspace)))
        asyncio.run(cli_env.store.create_session("second", cwd=str(cli_env.workspace)))
        asyncio.run(cli_env.store.create_session("other", cwd=str(cli_env.workspace.parent / "other")))

        result = CliRunner().invoke(app, ["run", "--continue", "--format", "json", "hello"], input="")

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["session_id"] == "second"
        assert [request.session_id for request in cli_env.provider.requests] == ["second"]

    def test_failed_setup_does_not_create_a_catalog_entry(
        self, cli_env: _CliEnv, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asyncio.run(cli_env.store.create_session("existing", cwd=str(cli_env.workspace)))

        def fail_build(*_args: Any, **_kwargs: Any) -> Any:
            raise ValueError("setup failed")

        monkeypatch.setattr("mycode_cli.main.build_agent", fail_build)

        result = CliRunner().invoke(app, ["run", "--format", "json", "hello"], input="")

        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "setup failed"
        assert [item["id"] for item in asyncio.run(cli_env.store.list_sessions())] == ["existing"]


def test_cli_rejects_non_positive_max_turns() -> None:
    result = CliRunner().invoke(app, ["run", "--max-turns", "0", "hello"])

    assert result.exit_code == 2
    assert result.stdout == ""
    # Typer forces colored output when GITHUB_ACTIONS is set, which splits option names with ANSI codes.
    stderr = click.unstyle(result.stderr)
    assert "--max-turns" in stderr
    assert "greater than or equal to 1" in stderr


def test_web_dev_enables_backend_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    run_args: dict[str, Any] = {}

    def fake_run(app_ref: Any, **kwargs: Any) -> None:
        run_args.update({"app_ref": app_ref, **kwargs})

    monkeypatch.setattr(uvicorn, "run", fake_run)

    result = CliRunner().invoke(app, ["web", "--dev", "--port", "8765"])

    assert result.exit_code == 0, result.output
    assert run_args["app_ref"] == "mycode_cli.server.app:create_api_app"
    assert run_args["port"] == 8765
    assert run_args["reload"] is True
    assert run_args["factory"] is True


def test_cli_rejects_session_options_before_subcommand() -> None:
    result = CliRunner().invoke(app, ["--model", "foo", "run", "hello"])

    assert result.exit_code == 2
    assert "only apply to the interactive session" in result.output


@pytest.mark.parametrize(
    ("args", "stdin", "expected"),
    [
        (["review", "this"], "", "review this"),
        ([], "piped prompt\n", "piped prompt"),
        (["review", "this"], "diff --git a b\n", "review this\n\ndiff --git a b"),
    ],
)
def test_run_reads_prompt_from_args_and_stdin(cli_env: _CliEnv, args: list[str], stdin: str, expected: str) -> None:
    result = CliRunner().invoke(app, ["run", *args], input=stdin)

    assert result.exit_code == 0, result.output
    assert result.stdout == "ok\n"
    [request] = cli_env.provider.requests
    _date_notice, prompt = request.messages[0]["content"]
    assert prompt == {"type": "text", "text": expected}


def test_run_refuses_a_session_open_in_another_process(cli_env: _CliEnv) -> None:
    asyncio.run(cli_env.store.create_session("s", cwd=str(cli_env.workspace)))

    with cli_env.store.lock("s", "the terminal UI"):
        result = CliRunner().invoke(app, ["run", "--session", "s", "--format", "json", "hello"], input="")

    assert result.exit_code == 1
    record = json.loads(result.stdout)
    assert record["is_error"] is True
    assert record["error"].startswith("session s is in use by the terminal UI (pid ")
    assert cli_env.provider.requests == []


def test_run_requires_a_prompt() -> None:
    result = CliRunner().invoke(app, ["run"], input="")

    assert result.exit_code == 2
    assert "provide a prompt" in result.output


def test_run_reports_unknown_session_as_json(cli_env: _CliEnv) -> None:
    result = CliRunner().invoke(
        app, ["run", "--provider", "openai", "--session", "nope", "--format", "json", "hello"], input=""
    )

    assert result.exit_code == 1
    assert result.stderr == ""
    assert cli_env.provider.requests == []
    assert json.loads(result.stdout) == {
        "type": "result",
        "is_error": True,
        "result": "",
        "error": "Unknown session: nope",
        "session_id": None,
        "provider": None,
        "model": None,
        "duration_ms": 0,
        "usage": {},
        "cost": None,
        "permission_denials": [],
    }


def test_cli_and_server_startup_stay_lazy_preserve_root_logger_and_handle_version_and_help() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""
                import sys
                import logging
                from mycode import Agent
                from mycode.providers import get_provider_adapter, list_supported_providers
                from mycode_cli.main import app

                assert "mycode_cli.server.app" not in sys.modules

                root = logging.getLogger()
                handlers, level = list(root.handlers), root.level
                from mycode_cli.server.app import create_api_app
                assert root.handlers == handlers and root.level == level
                from typer.testing import CliRunner

                for provider in list_supported_providers():
                    adapter = get_provider_adapter(provider)
                    adapter.api_key_from_env()
                    adapter.can_authenticate_from_env()
                    Agent(provider=provider, model="test-model", api_key="test-key")
                create_api_app()
                for option in ("--version", "--help"):
                    result = CliRunner().invoke(app, [option])
                    assert result.exit_code == 0, result.output
                loaded = {name for name in ("openai", "anthropic", "google.genai") if name in sys.modules}
                assert not loaded, loaded
            """),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
