"""Tests for config loading and provider resolution."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from mycode.models import _ModelsCatalog, resolve_model_metadata
from mycode.providers import get_provider_adapter, list_env_discoverable_providers
from mycode_cli.config import (
    McpServerConfig,
    ResolvedProvider,
    WebConfig,
    WebProviderConfig,
    get_settings,
    resolve_env_refs,
    resolve_provider,
    resolve_provider_choices,
    resolve_web_api_key,
    validate_global_config,
)
from mycode_cli.runtime import build_agent
from mycode_cli.sessions import SessionStore


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def patch_catalog(monkeypatch: pytest.MonkeyPatch, entries: dict[str, dict[str, object]]) -> None:
    catalog = _ModelsCatalog.model_validate_json(json.dumps({"models": entries})).models
    monkeypatch.setattr("mycode.models.load_models_catalog", lambda: catalog)


def build_test_agent(tmp_path: Path, settings, resolved):
    return build_agent(
        store=SessionStore(data_dir=tmp_path / "sessions"),
        settings=settings,
        resolved_provider=resolved,
        session_id="test",
    )


@pytest.fixture(autouse=True)
def clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def disable_live_models_dev_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_catalog(monkeypatch, {})


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home" / ".mycode"
    monkeypatch.setenv("MYCODE_HOME", str(home))
    return home


@pytest.fixture
def workspace(tmp_path: Path, config_home: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


class TestGetSettings:
    @pytest.mark.parametrize("threshold", [float("nan"), float("inf"), float("-inf")])
    def test_nonfinite_compact_threshold_is_rejected(
        self, config_home: Path, workspace: Path, threshold: float
    ) -> None:
        write_json(config_home / "config.json", {"compact_threshold": threshold})
        with pytest.raises(ValueError, match="compact_threshold"):
            get_settings(str(workspace))

    def test_web_key_resolution_honors_conventional_and_explicit_env_vars(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("EXA_API_KEY", "conventional-key")

        assert resolve_web_api_key(WebConfig(), "exa") == "conventional-key"

        web = WebConfig(exa=WebProviderConfig(api_key_env_var="EXPLICIT_EXA_KEY"))
        with pytest.raises(ValueError, match="EXPLICIT_EXA_KEY"):
            resolve_web_api_key(web, "exa")

    def test_rejects_invalid_web_provider_values(self, workspace: Path, config_home: Path) -> None:
        write_json(config_home / "config.json", {"web": {"fetch": "goggle"}})

        with pytest.raises(ValueError, match="web.fetch must be one of"):
            get_settings(str(workspace))

    def test_merges_web_selection_and_provider_keys(
        self,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_json(
            config_home / "config.json",
            {
                "web": {
                    "fetch": "tavily",
                    "search": "exa",
                    "exa": {"api_key": "${EXA_API_KEY}"},
                }
            },
        )
        write_json(
            workspace / ".mycode" / "config.json",
            {"web": {"fetch": "local", "search": "off"}},
        )
        monkeypatch.setenv("EXA_API_KEY", "exa-env-key")

        settings = get_settings(str(workspace))

        assert settings.web.fetch == "local"
        assert settings.web.search == "off"
        assert resolve_web_api_key(settings.web, "exa") == "exa-env-key"

    def test_default_tool_registration_tracks_web_search_config(
        self,
        tmp_path: Path,
        workspace: Path,
        config_home: Path,
    ) -> None:
        config: dict[str, object] = {"providers": {"openai": {"api_key": "sk-test"}}}
        write_json(config_home / "config.json", config)
        settings = get_settings(str(workspace))
        agent = build_test_agent(tmp_path, settings, resolve_provider(settings))

        assert agent.tools.get("webfetch") is not None
        assert agent.tools.get("websearch") is None

        config["web"] = {"search": "tavily"}
        write_json(config_home / "config.json", config)
        settings = get_settings(str(workspace))
        agent = build_test_agent(tmp_path, settings, resolve_provider(settings))

        assert agent.tools.get("webfetch") is not None
        assert agent.tools.get("websearch") is not None

    def test_merges_global_and_project_configs_from_project_to_cwd(self, tmp_path: Path, config_home: Path) -> None:
        project = tmp_path / "project"
        cwd = tmp_path / "project" / "apps" / "api"
        cwd.mkdir(parents=True)
        (project / ".git").mkdir()

        global_config = config_home / "config.json"
        project_config = project / ".mycode" / "config.json"
        cwd_config = cwd / ".mycode" / "config.json"
        write_json(
            global_config,
            {
                "providers": {
                    "shared": {
                        "type": "openai",
                        "api_key": "global-key",
                        "models": {"gpt-5-mini": {}},
                    }
                },
                "compact_threshold": 0.7,
            },
        )
        write_json(
            project_config,
            {
                "providers": {
                    "shared": {
                        "base_url": "https://root.example/v1",
                    }
                },
                "compact_threshold": 0.9,
            },
        )
        write_json(
            cwd_config,
            {
                "providers": {
                    "shared": {
                        "models": {"gpt-5.5": {}},
                    }
                },
            },
        )

        settings = get_settings(str(cwd.resolve()))

        assert settings.cwd == str(cwd.resolve())
        assert settings.project == str(project.resolve())
        assert settings.compact_threshold == 0.9
        assert settings.providers["shared"].api_key == "global-key"
        assert settings.providers["shared"].base_url == "https://root.example/v1"
        assert list(settings.providers["shared"].models) == ["gpt-5.5"]
        assert settings.config_paths == [
            str(global_config.resolve()),
            str(project_config.resolve()),
            str(cwd_config.resolve()),
        ]

    def test_uses_cwd_as_project_when_no_git_is_found(self, tmp_path: Path, config_home: Path) -> None:
        project = tmp_path / "project"
        cwd = project / "apps" / "api"
        cwd.mkdir(parents=True)
        write_json(project / ".mycode" / "config.json", {"compact_threshold": 0.5})
        write_json(cwd / ".mycode" / "config.json", {"compact_threshold": 0.6})

        settings = get_settings(str(cwd.resolve()))

        assert settings.project == str(cwd.resolve())
        assert settings.compact_threshold == 0.6
        assert settings.config_paths == [str((cwd / ".mycode" / "config.json").resolve())]

    def test_ignores_legacy_env_without_config(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, config_home: Path
    ) -> None:
        monkeypatch.setenv("MODEL", "openai:gpt-5.4")
        monkeypatch.setenv("BASE_URL", "https://env.example/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")

        settings = get_settings(str(workspace.resolve()))

        assert settings.providers == {}

    def test_ignores_agents_compat_config(self, tmp_path: Path, workspace: Path, config_home: Path) -> None:
        write_json(
            tmp_path / "home" / ".agents" / "config.json",
            {
                "providers": {
                    "compat": {
                        "type": "openai",
                        "models": {"gpt-5.5": {}},
                    }
                },
            },
        )

        settings = get_settings(str(workspace.resolve()))

        assert settings.providers == {}
        assert settings.config_paths == []

    def test_builtin_provider_without_models_uses_builtin_defaults(self, workspace: Path, config_home: Path) -> None:
        write_json(
            config_home / "config.json",
            {
                "providers": {"moonshotai": {"type": "moonshotai"}},
            },
        )

        settings = get_settings(str(workspace.resolve()))

        assert tuple(settings.providers["moonshotai"].models) == get_provider_adapter("moonshotai").default_models

    def test_builtin_provider_alias_can_omit_type(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENROUTER_API_KEY", "router-env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "openrouter": {
                        "models": {"deepseek/deepseek-v3.2": {}},
                    }
                },
            },
        )

        settings = get_settings(str(workspace.resolve()))
        resolved = resolve_provider(settings)

        assert settings.providers["openrouter"].type == "openrouter"
        assert list(settings.providers["openrouter"].models) == ["deepseek/deepseek-v3.2"]
        assert resolved.provider == "openrouter"
        assert resolved.model == "deepseek/deepseek-v3.2"
        assert resolved.api_key == "router-env-key"

    def test_custom_provider_alias_requires_type(self, workspace: Path, config_home: Path) -> None:
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "custom-provider": {
                        "base_url": "https://custom-endpoint.example/v1",
                    }
                }
            },
        )

        with pytest.raises(ValueError, match="provider 'custom-provider' must set 'type'"):
            get_settings(str(workspace.resolve()))

    def test_rejects_provider_names_with_slash(self, workspace: Path, config_home: Path) -> None:
        # A slash would make `provider/model` references ambiguous.
        write_json(config_home / "config.json", {"providers": {"team/openai": {"type": "openai"}}})

        with pytest.raises(ValueError, match="must not contain '/'"):
            get_settings(str(workspace.resolve()))

    def test_loads_permission_config(self, workspace: Path, config_home: Path) -> None:
        write_json(
            config_home / "config.json",
            {"permission": {"level": "readonly", "mode": "deny"}},
        )
        write_json(
            workspace / ".mycode" / "config.json",
            {"permission": "standard"},
        )

        settings = get_settings(str(workspace.resolve()))

        assert settings.permission.level == "standard"
        assert settings.permission.mode == "deny"

    def test_subagent_models_from_a_later_layer_replace_earlier_ones(self, workspace: Path, config_home: Path) -> None:
        write_json(config_home / "config.json", {"subagent": {"models": ["a/one", "b/two"]}})
        assert get_settings(str(workspace.resolve())).subagent.models == ("a/one", "b/two")

        write_json(workspace / ".mycode" / "config.json", {"subagent": {"models": [" c/three ", "c/three"]}})
        assert get_settings(str(workspace.resolve())).subagent.models == ("c/three",)

        write_json(workspace / ".mycode" / "config.json", {"subagent": {"models": []}})
        assert get_settings(str(workspace.resolve())).subagent.models == ()

    @pytest.mark.parametrize("subagent", [["a/one"], {"models": "a/one"}, {"models": ["a/one", ""]}, {"models": [3]}])
    def test_rejects_invalid_subagent_config(self, workspace: Path, config_home: Path, subagent: object) -> None:
        write_json(config_home / "config.json", {"subagent": subagent})

        with pytest.raises(ValueError, match="subagent"):
            get_settings(str(workspace.resolve()))

    def test_loads_full_codemode_and_mcp_servers(self, workspace: Path, config_home: Path) -> None:
        assert get_settings(str(workspace.resolve())).full_codemode is False
        write_json(
            config_home / "config.json",
            {
                "full_codemode": True,
                "mcp": {
                    "servers": {
                        "github": {
                            "command": "npx",
                            "args": ["-y", "server-github"],
                            "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"},
                            "permission": "standard",
                            "direct": True,
                        },
                        "linear": {"url": "https://mcp.linear.app/mcp", "timeout": 120},
                    }
                },
            },
        )
        write_json(
            workspace / ".mycode" / "config.json",
            {
                "full_codemode": False,
                "mcp": {"servers": {"linear": {"url": "https://example.com/mcp", "description": "Linear issues"}}},
            },
        )

        settings = get_settings(str(workspace.resolve()))

        assert settings.full_codemode is False
        assert settings.mcp.servers == {
            "github": McpServerConfig(
                command="npx",
                args=("-y", "server-github"),
                env={"GITHUB_TOKEN": "${GITHUB_TOKEN}"},
                permission="standard",
                direct=True,
            ),
            # A later layer replaces the server as a whole.
            "linear": McpServerConfig(url="https://example.com/mcp", description="Linear issues"),
        }

    @pytest.mark.parametrize(
        ("config", "message"),
        [
            ({"full_codemode": "yes"}, "full_codemode must be a boolean"),
            ({"mcp": {"servers": []}}, "mcp.servers must be an object"),
            ({"mcp": {"servers": {"a": {}}}}, "exactly one of 'command' and 'url'"),
            ({"mcp": {"servers": {"a": {"command": "x", "url": "https://x"}}}}, "exactly one of"),
            ({"mcp": {"servers": {"a__b": {"command": "x"}}}}, "mcp server name 'a__b'"),
            ({"mcp": {"servers": {"-a": {"command": "x"}}}}, "mcp server name '-a'"),
            ({"mcp": {"servers": {"a.b": {"command": "x"}}}}, "mcp server name 'a.b'"),
            ({"mcp": {"servers": {"a-b": {"command": "x"}, "a_b": {"command": "y"}}}}, "module 'mcp_a_b'"),
            ({"mcp": {"servers": {"a": {"command": "x", "args": "-y"}}}}, "mcp.servers.a.args"),
            ({"mcp": {"servers": {"a": {"command": "x", "env": {"K": 1}}}}}, "mcp.servers.a.env"),
            ({"mcp": {"servers": {"a": {"command": "x", "headers": {}}}}}, "headers needs 'url'"),
            ({"mcp": {"servers": {"a": {"url": "https://x", "env": {}}}}}, "need 'command'"),
            ({"mcp": {"servers": {"a": {"url": "ftp://x"}}}}, "mcp.servers.a.url"),
            ({"mcp": {"servers": {"a": {"command": "x", "permission": "all"}}}}, "unsupported permission level"),
            ({"mcp": {"servers": {"a": {"command": "x", "timeout": 0}}}}, "timeout must be a positive integer"),
            ({"mcp": {"servers": {"a": {"command": "x", "timeout": True}}}}, "timeout must be a positive integer"),
            ({"mcp": {"servers": {"a": {"command": "x", "direct": "yes"}}}}, "mcp.servers.a.direct must be a boolean"),
        ],
    )
    def test_rejects_invalid_full_codemode_and_mcp_config(
        self, workspace: Path, config_home: Path, config: dict[str, object], message: str
    ) -> None:
        write_json(config_home / "config.json", config)

        with pytest.raises(ValueError, match=re.escape(message)):
            get_settings(str(workspace.resolve()))

    def test_rejects_mcp_servers_whose_modules_collide_across_layers(self, workspace: Path, config_home: Path) -> None:
        write_json(config_home / "config.json", {"mcp": {"servers": {"my-tools": {"command": "x"}}}})
        write_json(workspace / ".mycode" / "config.json", {"mcp": {"servers": {"my_tools": {"command": "y"}}}})

        with pytest.raises(ValueError, match="both become Python module 'mcp_my_tools'"):
            get_settings(str(workspace.resolve()))

    def test_global_config_writes_keep_full_codemode_and_mcp(self) -> None:
        config = {
            "full_codemode": True,
            "mcp": {"servers": {"docs": {"url": "https://docs.example/mcp", "headers": {}}}},
        }

        assert validate_global_config(config) == {
            "full_codemode": True,
            "mcp": {"servers": {"docs": {"url": "https://docs.example/mcp"}}},
        }

    def test_resolve_env_refs_reads_references(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TEST_MCP_TOKEN", "secret")
        values = {"Authorization": "${TEST_MCP_TOKEN}", "X-Plain": "plain"}

        assert resolve_env_refs(values, "mcp.servers.a.headers") == {"Authorization": "secret", "X-Plain": "plain"}
        with pytest.raises(ValueError, match=r"'TEST_MCP_UNSET' referenced by mcp.servers.a.env.K"):
            resolve_env_refs({"K": "${TEST_MCP_UNSET}"}, "mcp.servers.a.env")

    def test_rejects_invalid_permission_value(self, workspace: Path, config_home: Path) -> None:
        write_json(config_home / "config.json", {"permission": {"level": "careless"}})

        with pytest.raises(ValueError, match="unsupported permission level 'careless'"):
            get_settings(str(workspace.resolve()))

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("context_window", True),
        ],
    )
    def test_rejects_invalid_model_override_types(
        self,
        workspace: Path,
        config_home: Path,
        field: str,
        value: object,
    ) -> None:
        config_path = config_home / "config.json"
        write_json(
            config_path,
            {"providers": {"openai": {"models": {"gpt-5": {field: value}}}}},
        )

        with pytest.raises(ValueError, match=rf"{config_path}.*{field}"):
            get_settings(str(workspace.resolve()))

    def test_reports_malformed_config_with_its_path(self, workspace: Path, config_home: Path) -> None:
        config_path = config_home / "config.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{", encoding="utf-8")

        with pytest.raises(ValueError, match=rf"invalid config {config_path}"):
            get_settings(str(workspace.resolve()))


class TestResolveProvider:
    def test_google_vertex_auto_discovery_requires_cloud_api_key(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = get_settings(str(workspace.resolve()))
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-project")

        assert resolve_provider_choices(settings) == []

        monkeypatch.setenv("GOOGLE_CLOUD_API_KEY", "cloud-key")

        choices = resolve_provider_choices(settings)
        assert [choice.provider for choice in choices] == ["google_vertex"]
        assert choices[0].api_key == "cloud-key"

    def test_configured_google_vertex_is_available_with_adc_project(
        self,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_json(config_home / "config.json", {"providers": {"vertex": {"type": "google_vertex"}}})
        monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-project")

        settings = get_settings(str(workspace.resolve()))
        choices = resolve_provider_choices(settings)
        resolved = resolve_provider(settings)

        assert [choice.provider_name for choice in choices] == ["vertex"]
        assert resolved.provider == "google_vertex"
        assert resolved.api_key is None

    def test_configured_google_vertex_is_unavailable_without_cloud_auth(
        self, workspace: Path, config_home: Path
    ) -> None:
        write_json(config_home / "config.json", {"providers": {"vertex": {"type": "google_vertex"}}})
        settings = get_settings(str(workspace.resolve()))

        assert resolve_provider_choices(settings) == []
        with pytest.raises(ValueError, match="no available providers found"):
            resolve_provider(settings)

    @pytest.mark.parametrize(
        ("provider_name", "env_name", "env_value", "model", "expected_model"),
        [
            ("moonshotai", "MOONSHOT_API_KEY", "moonshot-env-key", "kimi-k2-thinking", "kimi-k2-thinking"),
            ("google", "GEMINI_API_KEY", "gemini-env-key", None, get_provider_adapter("google").default_models[0]),
            (
                "alibaba",
                "DASHSCOPE_API_KEY",
                "dashscope-env-key",
                None,
                get_provider_adapter("alibaba").default_models[0],
            ),
        ],
    )
    def test_accepts_raw_supported_providers(
        self,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        provider_name: str,
        env_name: str,
        env_value: str,
        model: str | None,
        expected_model: str,
    ) -> None:
        monkeypatch.setenv(env_name, env_value)

        resolved = resolve_provider(get_settings(str(workspace.resolve())), provider_name=provider_name, model=model)

        assert resolved.provider == provider_name
        assert resolved.model == expected_model
        assert resolved.api_key == env_value

    def test_uses_configured_api_key_and_base_url_before_default_env(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "env-key")
        monkeypatch.setenv("BASE_URL", "https://env.example/v1")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "shared": {
                        "type": "anthropic",
                        "api_key": "config-key",
                        "base_url": "https://config.example/v1",
                        "models": {"claude-sonnet-4-6": {}},
                    }
                },
            },
        )

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider == "anthropic"
        assert resolved.model == "claude-sonnet-4-6"
        assert resolved.api_key == "config-key"
        assert resolved.api_base == "https://config.example/v1"

    def test_legacy_max_tokens_only_applies_to_generic_openai_chat(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "generic": {
                        "type": "openai_chat",
                        "api_key": "config-key",
                        "base_url": "https://compat.example/v1",
                        "legacy_max_tokens": True,
                        "models": {"some-model": {}},
                    },
                    "vendor": {
                        "type": "deepseek",
                        "legacy_max_tokens": True,
                        "models": {"deepseek-v4-flash": {}},
                    },
                },
            },
        )

        settings = get_settings(str(workspace.resolve()))
        generic = resolve_provider(settings, provider_name="generic", model="some-model")
        vendor = resolve_provider(settings, provider_name="vendor", model="deepseek-v4-flash")

        assert generic.legacy_max_tokens is True
        assert vendor.legacy_max_tokens is False

    def test_reads_api_key_from_configured_env_var_before_default_env(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "default-env-key")
        monkeypatch.setenv("OPENROUTER_API_KEY", "router-env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "router": {
                        "type": "openai_chat",
                        "api_key": "${OPENROUTER_API_KEY}",
                        "base_url": "https://openrouter.ai/api/v1",
                        "models": {"openai/gpt-5": {}},
                    }
                },
            },
        )

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.api_key == "router-env-key"

    def test_skips_configured_provider_without_credentials(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "openai-env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "router": {
                        "type": "openai_chat",
                        "api_key": "${OPENROUTER_API_KEY}",
                        "base_url": "https://openrouter.ai/api/v1",
                        "models": {"openai/gpt-5": {}},
                    }
                },
            },
        )

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider == "openai"
        assert resolved.api_key == "openai-env-key"

    def test_auto_discovers_first_env_provider(self, workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "openai-env-key")
        monkeypatch.setenv("MOONSHOT_API_KEY", "moonshot-env-key")

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider_name == "openai"
        assert resolved.provider == "openai"
        assert resolved.model == get_provider_adapter("openai").default_models[0]
        assert resolved.api_key == "openai-env-key"

    def test_auto_discovery_prefers_configured_provider_with_credentials(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "shared": {
                        "type": "openai",
                        "api_key": "config-openai-key",
                        "models": {"gpt-5.4-mini": {}},
                    }
                }
            },
        )

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider_name == "shared"
        assert resolved.provider == "openai"
        assert resolved.model == "gpt-5.4-mini"
        assert resolved.api_key == "config-openai-key"

    def test_auto_discovery_prefers_deepseek_before_openrouter(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-env-key")
        monkeypatch.setenv("OPENROUTER_API_KEY", "openrouter-env-key")

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider_name == "deepseek"
        assert resolved.provider == "deepseek"
        assert resolved.model == get_provider_adapter("deepseek").default_models[0]
        assert resolved.api_key == "deepseek-env-key"

    def test_explicit_provider_name_does_not_fall_back(
        self, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "openai-env-key")
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "claude": {
                        "type": "anthropic",
                        "models": {"claude-sonnet-4-6": {}},
                    }
                },
            },
        )

        with pytest.raises(ValueError, match="provider 'claude' is selected"):
            resolve_provider(
                get_settings(str(workspace.resolve())),
                provider_name="claude",
            )

    def test_ignores_anthropic_auth_token_env(self, workspace: Path, config_home: Path, monkeypatch) -> None:
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "env-token")

        with pytest.raises(ValueError, match="no available providers found") as exc_info:
            resolve_provider(get_settings(str(workspace.resolve())))

        assert "ANTHROPIC_API_KEY" in str(exc_info.value)
        assert "ANTHROPIC_AUTH_TOKEN" not in str(exc_info.value)

    def test_errors_when_no_providers_are_available(self, workspace: Path, config_home: Path) -> None:
        with pytest.raises(ValueError, match="no available providers found"):
            resolve_provider(get_settings(str(workspace.resolve())))


class TestAgentCapabilities:
    def test_catalog_metadata_drives_agent_capabilities(
        self, tmp_path: Path, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        patch_catalog(
            monkeypatch,
            {
                "gpt-4.1-mini": {
                    "context_window": 1_000_000,
                    "max_output_tokens": 32_768,
                    "supports_image_input": True,
                    "supports_pdf_input": True,
                }
            },
        )
        write_json(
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
        agent = build_test_agent(tmp_path, settings, resolved)

        assert agent.max_tokens == 32_768
        assert agent.context_window == 1_000_000
        assert agent.supports_image_input is True
        assert agent.supports_pdf_input is True

    def test_config_model_metadata_overrides_catalog_values(
        self, tmp_path: Path, workspace: Path, config_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        patch_catalog(
            monkeypatch,
            {
                "gpt-5.5": {
                    "context_window": 400_000,
                    "max_output_tokens": 128_000,
                    "reasoning_efforts": ["low", "high"],
                }
            },
        )
        write_json(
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
        agent = build_test_agent(tmp_path, settings, resolved)

        assert agent.context_window == 500_000
        assert agent.max_tokens == 64_000
        assert agent.supports_image_input is True
        assert resolved.reasoning_efforts == ()


@pytest.mark.parametrize(
    ("accepted", "requested", "expected"),
    [
        (("low", "medium", "high"), "medium", "medium"),
        (("low", "high", "max"), "medium", "high"),
        (("none", "high"), "low", "high"),
        (("low", "medium", "high"), "xhigh", "high"),
        (("medium", "high", "xhigh"), "none", "medium"),
        (("low", "high"), None, None),
        ((), "high", None),
    ],
)
def test_with_effort_at_least_rounds_up_to_an_accepted_effort(
    accepted: tuple[str, ...], requested: str | None, expected: str | None
) -> None:
    resolved = ResolvedProvider(
        provider_name="openai",
        provider="openai",
        model="m",
        api_key="k",
        api_base=None,
        metadata=resolve_model_metadata(provider="openai", model="m"),
        reasoning_efforts=accepted,
        reasoning_effort="low",
    )

    assert resolved.with_effort_at_least(requested).reasoning_effort == expected
