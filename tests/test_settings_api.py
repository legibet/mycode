"""Tests for the /api/settings endpoints.

Scope: only behaviours that are easy to break and not covered elsewhere —
secret masking, the three-state ``api_key`` PUT semantics, and the
settings write-normalisation edge cases that aren't already tested via
``get_settings``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from mycode.providers import get_provider_adapter, list_env_discoverable_providers
from mycode_cli.server.app import create_api_app


@pytest.fixture(autouse=True)
def clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for provider in list_env_discoverable_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "home" / ".mycode"
    monkeypatch.setenv("MYCODE_HOME", str(target))
    return target


@pytest.fixture
def client(home: Path) -> Iterator[TestClient]:
    del home
    with TestClient(create_api_app()) as client:
        yield client


def _write_config(home: Path, payload: dict[str, object]) -> None:
    path = home / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


class TestSettingsApi:
    def test_masks_secrets_reports_env_presence_and_preserves_keys_on_save(
        self,
        client: TestClient,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "set")
        monkeypatch.setenv("EXA_API_KEY", "set")
        _write_config(
            home,
            {
                "providers": {
                    "anthropic": {"type": "anthropic", "api_key": "sk-secret"},
                    "router": {"type": "openrouter", "api_key": "${MY_CUSTOM_KEY}"},
                },
                "web": {
                    "fetch": "exa",
                    "search": "tavily",
                    "exa": {"api_key": "exa-secret"},
                    "tavily": {"api_key": "${TAVILY_CUSTOM_KEY}"},
                },
            },
        )

        body = client.get("/api/settings").json()
        assert body["config"]["providers"]["anthropic"]["api_key"] is None
        assert body["config"]["providers"]["anthropic"]["api_key_saved"] is True
        assert body["config"]["providers"]["router"]["api_key"] == "${MY_CUSTOM_KEY}"
        assert body["config"]["providers"]["router"]["api_key_saved"] is False
        assert body["config"]["web"]["exa"] == {"api_key": None, "api_key_saved": True}
        assert body["config"]["web"]["tavily"] == {"api_key": "${TAVILY_CUSTOM_KEY}", "api_key_saved": False}
        assert body["env"]["ANTHROPIC_API_KEY"] is True
        assert body["env"]["MY_CUSTOM_KEY"] is False
        assert body["env"]["EXA_API_KEY"] is True
        assert body["env"]["TAVILY_CUSTOM_KEY"] is False

        response = client.put(
            "/api/settings",
            json={
                "config": {
                    "providers": {
                        "anthropic": {"type": "anthropic", "api_key": None},
                        "router": {"type": "openrouter", "api_key": None},
                    },
                    "web": {
                        "fetch": "exa",
                        "search": "off",
                        "exa": {"api_key": None},
                        "tavily": {"api_key": None},
                    },
                }
            },
        )
        assert response.status_code == 200
        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk["providers"]["anthropic"]["api_key"] == "sk-secret"
        assert on_disk["providers"]["router"]["api_key"] == "${MY_CUSTOM_KEY}"
        assert on_disk["web"] == {
            "fetch": "exa",
            "search": "off",
            "exa": {"api_key": "exa-secret"},
            "tavily": {"api_key": "${TAVILY_CUSTOM_KEY}"},
        }

    def test_get_returns_empty_when_no_file(self, client: TestClient, home: Path) -> None:
        body = client.get("/api/settings").json()
        assert body["exists"] is False
        assert body["config"] == {}

    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            ({}, "sk-old"),
            ({"api_key": None}, "sk-old"),
            ({"api_key": ""}, None),
            ({"api_key": "sk-new"}, "sk-new"),
        ],
    )
    @pytest.mark.parametrize(("section", "provider"), [("providers", "anthropic"), ("web", "exa")])
    def test_put_api_key_three_states(
        self,
        client: TestClient,
        home: Path,
        entry: dict[str, str | None],
        expected: str | None,
        section: str,
        provider: str,
    ) -> None:
        _write_config(home, {section: {provider: {"api_key": "sk-old"}}})

        response = client.put(
            "/api/settings",
            json={"config": {section: {provider: entry}}},
        )
        assert response.status_code == 200, response.text

        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk.get(section, {}).get(provider, {}).get("api_key") == expected

    def test_presents_model_map_as_list_and_overrides_while_storing_map(self, client: TestClient, home: Path) -> None:
        response = client.put(
            "/api/settings",
            json={
                "config": {
                    "providers": {
                        "custom": {
                            "type": "openai_chat",
                            "base_url": "https://example.test/v1",
                            "models": {
                                "custom-model": {"context_window": 128000, "reasoning_efforts": []},
                                "plain-model": {},
                            },
                            "api_key": "sk",
                            "supports_reasoning_effort": True,
                            "legacy_max_tokens": True,
                        }
                    },
                }
            },
        )
        assert response.status_code == 200
        loaded = client.get("/api/settings")
        assert loaded.status_code == 200
        for body in (response.json(), loaded.json()):
            provider = body["config"]["providers"]["custom"]
            assert provider["models"] == ["custom-model", "plain-model"]
            assert provider["model_overrides"] == {"custom-model": {"context_window": 128000, "reasoning_efforts": []}}
            assert provider["supports_reasoning_effort"] is True
            assert provider["legacy_max_tokens"] is True

        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk["providers"]["custom"] == {
            "type": "openai_chat",
            "base_url": "https://example.test/v1",
            "models": {"custom-model": {"context_window": 128000, "reasoning_efforts": []}, "plain-model": {}},
            "api_key": "sk",
            "supports_reasoning_effort": True,
            "legacy_max_tokens": True,
        }

    @pytest.mark.parametrize(
        ("config", "error"),
        [
            ({"providers": "not-an-object"}, "providers must be an object"),
            ({"providers": {"weird": {"type": "not-a-real-provider"}}}, "unsupported type"),
            ({"compact_threshold": float("nan")}, "compact_threshold"),
        ],
    )
    def test_put_rejects_invalid_input(
        self,
        client: TestClient,
        home: Path,
        config: dict[str, object],
        error: str,
    ) -> None:
        _write_config(home, {"providers": {"anthropic": {"api_key": "saved-secret"}}})
        before = (home / "config.json").read_bytes()
        response = client.put(
            "/api/settings",
            content=json.dumps({"config": config}),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert error in response.json()["detail"]
        assert (home / "config.json").read_bytes() == before


class TestSettingsWriteNormalization:
    """Edge cases that the round-trip API tests don't directly exercise."""

    def test_put_drops_empty_fields(self, client: TestClient, home: Path) -> None:
        response = client.put(
            "/api/settings",
            json={
                "config": {
                    "compact_threshold": None,
                    "permission": None,
                    "providers": {"anthropic": {"api_key": "", "base_url": None, "models": []}},
                }
            },
        )
        assert response.status_code == 200

        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk == {"providers": {"anthropic": {}}}

    def test_mcp_servers_stay_on_disk_and_out_of_the_response(self, client: TestClient, home: Path) -> None:
        _write_config(
            home,
            {
                "compact_threshold": 0.5,
                "mcp": {
                    "servers": {
                        "github": {"command": "github-mcp", "env": {"TOKEN": "secret"}},
                        "docs": {"url": "https://docs.example/mcp", "headers": {}},
                    }
                },
            },
        )

        loaded = client.get("/api/settings").json()["config"]
        assert loaded == {"compact_threshold": 0.5}

        response = client.put("/api/settings", json={"config": {"compact_threshold": 0.7, "mcp": {"servers": {}}}})
        assert response.status_code == 200
        assert response.json()["config"] == {"compact_threshold": 0.7}

        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk == {
            "compact_threshold": 0.7,
            "mcp": {
                "servers": {
                    "github": {"command": "github-mcp", "env": {"TOKEN": "secret"}},
                    "docs": {"url": "https://docs.example/mcp"},
                }
            },
        }

    def test_put_compact_threshold_false_persists_as_false(self, client: TestClient, home: Path) -> None:
        response = client.put("/api/settings", json={"config": {"compact_threshold": False}})
        assert response.status_code == 200

        on_disk = json.loads((home / "config.json").read_text(encoding="utf-8"))
        assert on_disk == {"compact_threshold": False}
