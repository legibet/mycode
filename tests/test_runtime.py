"""Tests for CLI runtime agent construction: tool exposure, web tools, and model capabilities."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import mycode.models as models
from mycode import Agent, ToolExecutionResult, ToolSpec
from mycode.models import ModelMetadata
from mycode.providers import get_provider_adapter, list_env_discoverable_providers
from mycode_cli.config import (
    McpConfig,
    McpServerConfig,
    ResolvedProvider,
    Settings,
    WebConfig,
    get_settings,
    resolve_provider,
)
from mycode_cli.mcp import McpServer
from mycode_cli.runtime import LocalAgentHost, build_agent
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
    metadata=ModelMetadata("openai", "gpt-5.5"),
)
_SERVERS = [_mcp_server("github"), _mcp_server("linear")]
_LOCAL = {"read", "write", "edit", "bash", "webfetch"}


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    home = tmp_path / "home"
    mycode_home = home / ".mycode"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCODE_HOME", str(mycode_home))
    return mycode_home


@pytest.fixture
def workspace(tmp_path: Path, config_home: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def write_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Callable[[dict[str, object]], None]]:
    with monkeypatch.context() as scoped:

        def _write(catalog: dict[str, object]) -> None:
            path = tmp_path / "models_catalog.json"
            path.write_text(json.dumps(catalog), encoding="utf-8")
            scoped.setattr(models, "_MODELS_CATALOG_PATH", path)
            models.load_models_catalog.cache_clear()

        models.load_models_catalog.cache_clear()
        yield _write
    models.load_models_catalog.cache_clear()


def _settings(tmp_path: Path, *, direct: tuple[str, ...] = ()) -> Settings:
    """Settings with the two servers, those named in ``direct`` as direct ones."""

    return Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        mcp=McpConfig(
            servers={
                "github": McpServerConfig(command="github-mcp", permission="standard", direct="github" in direct),
                "linear": McpServerConfig(command="linear-mcp", direct="linear" in direct),
            }
        ),
    )


def _parent(tmp_path: Path, *, direct: tuple[str, ...] = ()) -> Agent:
    store = SessionStore(data_dir=tmp_path / "sessions")
    settings = _settings(tmp_path, direct=direct)
    host = LocalAgentHost(store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent")
    return build_agent(
        store=store, settings=settings, resolved_provider=_RESOLVED, session_id="parent", agents=host, mcp=_SERVERS
    )


@pytest.mark.parametrize(
    ("direct", "expected_tools", "in_python_desc", "not_in_python_desc"),
    [
        pytest.param(
            (),
            _LOCAL | {"python", "search_tools", "agent"},
            ("`mcp_github`: github issues", "`mcp_linear`: linear issues"),
            ("get_issue",),
            id="all-code-mode",
        ),
        pytest.param(
            ("github",),
            _LOCAL | {"mcp__github__get_issue", "python", "search_tools", "agent"},
            ("`mcp_linear`: linear issues",),
            ("`mcp_github`", "get_issue"),
            id="mixed-direct-and-code-mode",
        ),
        pytest.param(
            ("github", "linear"),
            _LOCAL | {"mcp__github__get_issue", "mcp__linear__get_issue", "agent"},
            (),
            (),
            id="all-direct",
        ),
    ],
)
def test_mcp_servers_expose_direct_tools_or_code_mode_modules(
    tmp_path: Path,
    direct: tuple[str, ...],
    expected_tools: set[str],
    in_python_desc: tuple[str, ...],
    not_in_python_desc: tuple[str, ...],
) -> None:
    agent = _parent(tmp_path, direct=direct)

    assert set(agent.tools) == expected_tools
    description = agent.tools["python"].description if "python" in agent.tools else ""
    for text in in_python_desc:
        assert text in description
    for text in not_in_python_desc:
        assert text not in description


def test_default_tool_registration_tracks_web_search_config(tmp_path: Path) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")
    without_search = Settings(providers={}, cwd=str(tmp_path), project=str(tmp_path), web=WebConfig())
    agent = build_agent(store=store, settings=without_search, resolved_provider=_RESOLVED, session_id="test")

    assert agent.tools.get("webfetch") is not None
    assert agent.tools.get("websearch") is None

    with_search = Settings(providers={}, cwd=str(tmp_path), project=str(tmp_path), web=WebConfig(search="tavily"))
    agent = build_agent(store=store, settings=with_search, resolved_provider=_RESOLVED, session_id="test")

    assert agent.tools.get("webfetch") is not None
    assert agent.tools.get("websearch") is not None


class TestAgentCapabilities:
    def test_catalog_metadata_drives_agent_capabilities(
        self,
        tmp_path: Path,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        write_catalog: Callable[[dict[str, object]], None],
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        write_catalog(
            {
                "models": {
                    "gpt-4.1-mini": {
                        "context_window": 1_000_000,
                        "max_output_tokens": 32_768,
                        "supports_image_input": True,
                        "supports_pdf_input": True,
                    }
                }
            }
        )
        _write_json(
            config_home / "config.json",
            {
                "providers": {
                    "shared": {
                        "type": "openai",
                        "models": {"gpt-4.1-mini": {}},
                    }
                },
            },
        )

        settings = get_settings(str(workspace.resolve()))
        resolved = resolve_provider(settings)
        agent = build_agent(
            store=SessionStore(data_dir=tmp_path / "sessions"),
            settings=settings,
            resolved_provider=resolved,
            session_id="test",
        )

        assert agent.max_tokens == 32_768
        assert agent.context_window == 1_000_000
        assert agent.supports_image_input is True
        assert agent.supports_pdf_input is True

    def test_config_model_metadata_overrides_catalog_values(
        self,
        tmp_path: Path,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        write_catalog: Callable[[dict[str, object]], None],
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        write_catalog(
            {
                "models": {
                    "gpt-5.5": {
                        "context_window": 400_000,
                        "max_output_tokens": 128_000,
                        "reasoning_efforts": ["low", "high"],
                    }
                }
            }
        )
        _write_json(
            config_home / "config.json",
            {
                "providers": {
                    "openai": {
                        "models": {
                            "gpt-5.5": {
                                "context_window": 500_000,
                                "max_output_tokens": 64_000,
                                "reasoning_efforts": [],
                                "supports_image_input": True,
                            }
                        }
                    }
                },
            },
        )

        settings = get_settings(str(workspace.resolve()))
        resolved = resolve_provider(settings)
        agent = build_agent(
            store=SessionStore(data_dir=tmp_path / "sessions"),
            settings=settings,
            resolved_provider=resolved,
            session_id="test",
        )

        assert agent.context_window == 500_000
        assert agent.max_tokens == 64_000
        assert agent.supports_image_input is True
        assert resolved.reasoning_efforts == ()
