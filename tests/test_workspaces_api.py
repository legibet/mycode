"""Tests for the workspace files listing endpoint."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from mycode.providers import get_provider_adapter, list_supported_providers
from mycode_cli.server.app import create_api_app


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MYCODE_HOME", str(home / ".mycode"))
    for provider in list_supported_providers():
        for env_name in get_provider_adapter(provider).env_api_key_names:
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    monkeypatch.delenv("EXA_API_KEY", raising=False)


def _client() -> TestClient:
    return TestClient(create_api_app())


def test_files_lists_completion_candidates(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / ".env").write_text("K=V", encoding="utf-8")
    (tmp_path / "note.txt").write_text("hi", encoding="utf-8")
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    (tmp_path / "doc.pdf").write_bytes(b"%PDF-1.4 rest")

    with _client() as client:
        body = client.get("/api/workspaces/files", params={"cwd": str(tmp_path)}).json()
        filtered = client.get(
            "/api/workspaces/files",
            params={"cwd": str(tmp_path), "prefix": "pi"},
        ).json()

    assert [(entry["path"], entry["kind"]) for entry in body["entries"]] == [
        ("src/", "directory"),
        (".env", "text"),
        ("doc.pdf", "document"),
        ("note.txt", "text"),
        ("pic.png", "image"),
    ]
    assert filtered["entries"] == [{"name": "pic.png", "path": "pic.png", "kind": "image"}]


@pytest.mark.parametrize(("count", "truncated"), [(100, False), (101, True)])
def test_files_caps_at_limit_and_flags_truncated(tmp_path: Path, count: int, truncated: bool) -> None:
    for i in range(count):
        (tmp_path / f"f{i:03d}.py").write_text("x", encoding="utf-8")

    with _client() as client:
        body = client.get("/api/workspaces/files", params={"cwd": str(tmp_path)}).json()

    assert len(body["entries"]) == 100
    assert body["truncated"] is truncated


def test_workspace_symlink_cannot_attach_file_outside_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8)
    (workspace / "link.png").symlink_to(outside)

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    with _client() as client:
        listing = client.get("/api/workspaces/files", params={"cwd": str(workspace)}).json()
        response = client.post(
            "/api/chat",
            json={
                "cwd": str(workspace),
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "input": [
                    {
                        "type": "image",
                        "path": "link.png",
                        "is_attachment": True,
                    }
                ],
            },
        )

    assert listing["entries"] == []
    assert response.status_code == 400
    assert response.json()["detail"] == "path outside workspace: link.png"
