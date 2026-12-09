"""Tests for config loading and provider resolution."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import mycode.models as models
from mycode.models import ModelMetadata
from mycode.providers import get_provider_adapter, list_env_discoverable_providers
from mycode_cli.config import (
    McpServerConfig,
    ResolvedProvider,
    WebConfig,
    WebProviderConfig,
    get_settings,
    resolve_provider,
    resolve_provider_choices,
    resolve_web_api_key,
)


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


@pytest.fixture(autouse=True)
def clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_LOCATION", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)


@pytest.fixture(autouse=True)
def empty_models_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    path = tmp_path / "models_catalog.json"
    path.write_text('{"models": {}}', encoding="utf-8")
    with monkeypatch.context() as scoped:
        scoped.setattr(models, "_MODELS_CATALOG_PATH", path)
        models.load_models_catalog.cache_clear()
        yield
    models.load_models_catalog.cache_clear()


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

    def test_builtin_provider_without_models_uses_builtin_defaults(self, workspace: Path, config_home: Path) -> None:
        write_json(
            config_home / "config.json",
            {
                "providers": {"moonshotai": {"type": "moonshotai"}},
            },
        )

        settings = get_settings(str(workspace.resolve()))

        configured_models = tuple(settings.providers["moonshotai"].models)
        assert configured_models
        assert all(model.startswith("kimi-") for model in configured_models)
        assert configured_models == get_provider_adapter("moonshotai").default_models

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

    def test_loads_mcp_servers(self, workspace: Path, config_home: Path) -> None:
        write_json(
            config_home / "config.json",
            {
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
            {"mcp": {"servers": {"linear": {"url": "https://example.com/mcp", "description": "Linear issues"}}}},
        )

        settings = get_settings(str(workspace.resolve()))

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
            pytest.param(
                {"compact_threshold": float("nan")},
                "compact_threshold must be a number in [0, 1] or false",
                id="compact-threshold-nan",
            ),
            pytest.param(
                {"compact_threshold": float("inf")},
                "compact_threshold must be a number in [0, 1] or false",
                id="compact-threshold-inf",
            ),
            pytest.param(
                {"compact_threshold": float("-inf")},
                "compact_threshold must be a number in [0, 1] or false",
                id="compact-threshold-neg-inf",
            ),
            pytest.param({"web": {"fetch": "goggle"}}, "web.fetch must be one of", id="web-fetch"),
            pytest.param({"web": {"search": "google"}}, "web.search must be one of", id="web-search"),
            pytest.param(
                {"permission": {"level": "careless"}},
                "unsupported permission level 'careless'",
                id="permission-level",
            ),
            pytest.param({"subagent": ["a/one"]}, "subagent must be an object", id="subagent-non-object"),
            pytest.param(
                {"subagent": {"models": "a/one"}},
                "subagent.models must be a list of model references",
                id="subagent-models-str",
            ),
            pytest.param(
                {"subagent": {"models": ["a/one", ""]}},
                "subagent.models must be a list of model references",
                id="subagent-models-empty",
            ),
            pytest.param(
                {"subagent": {"models": [3]}},
                "subagent.models must be a list of model references",
                id="subagent-models-non-str",
            ),
            pytest.param({"providers": "anthropic"}, "providers must be an object", id="providers-str"),
            pytest.param({"providers": []}, "providers must be an object", id="providers-list"),
            pytest.param(
                {"providers": {"custom-provider": {"base_url": "https://custom-endpoint.example/v1"}}},
                "provider 'custom-provider' must set 'type'",
                id="custom-provider-missing-type",
            ),
            pytest.param(
                {"providers": {"team/openai": {"type": "openai"}}},
                "provider name 'team/openai' must not contain '/'",
                id="provider-name-slash",
            ),
            pytest.param(
                {"providers": {"weird": {"type": "not-a-real-provider"}}},
                "provider 'weird': unsupported type 'not-a-real-provider'",
                id="provider-unknown-type",
            ),
            pytest.param(
                {"providers": {"custom": {"type": "openai_chat", "supports_reasoning_effort": "yes"}}},
                "provider 'custom': supports_reasoning_effort must be a boolean",
                id="provider-supports-reasoning-effort-non-bool",
            ),
            pytest.param(
                {"providers": {"custom": {"type": "openai_chat", "legacy_max_tokens": "yes"}}},
                "provider 'custom': legacy_max_tokens must be a boolean",
                id="provider-legacy-max-tokens-non-bool",
            ),
            pytest.param(
                {"providers": {"openai": {"models": {"gpt-5": {"context_window": True}}}}},
                "provider 'openai': model 'gpt-5': context_window must be an integer",
                id="model-context-window-bool",
            ),
            pytest.param(
                {"providers": {"openai": {"models": {"gpt-5": {"context_window": "128000"}}}}},
                "provider 'openai': model 'gpt-5': context_window must be an integer",
                id="model-context-window-str",
            ),
        ],
    )
    def test_rejects_invalid_config(
        self, workspace: Path, config_home: Path, config: dict[str, object], message: str
    ) -> None:
        write_json(config_home / "config.json", config)

        with pytest.raises(ValueError, match=re.escape(message)):
            get_settings(str(workspace.resolve()))

    @pytest.mark.parametrize(
        ("config", "message"),
        [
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
    def test_rejects_invalid_mcp_config(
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

    @pytest.mark.parametrize(
        ("raw_text", "detail"),
        [
            pytest.param("{", "", id="malformed-json"),
            pytest.param(
                json.dumps({"providers": {"openai": {"models": {"gpt-5": {"context_window": True}}}}}),
                "context_window must be an integer",
                id="schema-error",
            ),
        ],
    )
    def test_reports_invalid_config_with_its_path(
        self, workspace: Path, config_home: Path, raw_text: str, detail: str
    ) -> None:
        config_path = config_home / "config.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text(raw_text, encoding="utf-8")

        with pytest.raises(ValueError, match=rf"invalid config {re.escape(str(config_path))}: .*{re.escape(detail)}"):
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

    @pytest.mark.parametrize(
        ("configured_api_key", "extra_env", "expected_key"),
        [
            pytest.param("config-key", {}, "config-key", id="literal"),
            pytest.param("${CUSTOM_API_KEY}", {"CUSTOM_API_KEY": "custom-env-key"}, "custom-env-key", id="env-ref"),
        ],
    )
    def test_uses_configured_api_key_and_base_url_before_default_env(
        self,
        workspace: Path,
        config_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        configured_api_key: str,
        extra_env: dict[str, str],
        expected_key: str,
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "default-env-key")
        for name, value in extra_env.items():
            monkeypatch.setenv(name, value)
        write_json(
            config_home / "config.json",
            {
                "providers": {
                    "shared": {
                        "type": "openai",
                        "api_key": configured_api_key,
                        "base_url": "https://config.example/v1",
                        "models": {"gpt-5.5": {}},
                    }
                },
            },
        )

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider == "openai"
        assert resolved.model == "gpt-5.5"
        assert resolved.api_key == expected_key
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

    @pytest.mark.parametrize(
        ("env", "expected_provider", "expected_key"),
        [
            pytest.param(
                {"OPENAI_API_KEY": "openai-env-key", "MOONSHOT_API_KEY": "moonshot-env-key"},
                "openai",
                "openai-env-key",
                id="openai-before-moonshotai",
            ),
            pytest.param(
                {"DEEPSEEK_API_KEY": "deepseek-env-key", "OPENROUTER_API_KEY": "openrouter-env-key"},
                "deepseek",
                "deepseek-env-key",
                id="deepseek-before-openrouter",
            ),
        ],
    )
    def test_auto_discovery_follows_provider_precedence(
        self,
        workspace: Path,
        monkeypatch: pytest.MonkeyPatch,
        env: dict[str, str],
        expected_provider: str,
        expected_key: str,
    ) -> None:
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        resolved = resolve_provider(get_settings(str(workspace.resolve())))

        assert resolved.provider_name == expected_provider
        assert resolved.provider == expected_provider
        assert resolved.model
        assert resolved.model == get_provider_adapter(expected_provider).default_models[0]
        assert resolved.api_key == expected_key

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

    def test_errors_when_no_providers_are_available(self, workspace: Path, config_home: Path) -> None:
        with pytest.raises(ValueError, match="no available providers found"):
            resolve_provider(get_settings(str(workspace.resolve())))


def test_web_key_resolution_honors_conventional_and_explicit_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXA_API_KEY", "conventional-key")

    assert resolve_web_api_key(WebConfig(), "exa") == "conventional-key"

    web = WebConfig(exa=WebProviderConfig(api_key_env_var="EXPLICIT_EXA_KEY"))
    with pytest.raises(ValueError, match="EXPLICIT_EXA_KEY"):
        resolve_web_api_key(web, "exa")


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
        metadata=ModelMetadata(provider="openai", model="m"),
        reasoning_efforts=accepted,
        reasoning_effort="low",
    )

    assert resolved.with_effort_at_least(requested).reasoning_effort == expected
