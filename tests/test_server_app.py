"""Tests for FastAPI app behavior."""

from __future__ import annotations

import asyncio
import copy
import json
import shlex
import string
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from threading import Event as ThreadEvent
from types import SimpleNamespace
from typing import Any, cast, override

import httpx2
import pytest
from conftest import FakeAgent, image_bytes, pdf_bytes
from fastapi import Request
from starlette.testclient import TestClient
from starlette.types import Message

from mycode import Event, TextEvent, UsageEvent
from mycode.agent import PersistCallback
from mycode.compact import build_marker
from mycode.messages import ConversationMessage, RewindMarker, build_message, text_block
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent, TextDelta
from mycode.session import SessionStore as TimelineStore
from mycode_cli.attachments import MAX_PDF_PAGES
from mycode_cli.background import BackgroundJob, BackgroundJobs, job_id
from mycode_cli.server.app import create_api_app, create_app
from mycode_cli.server.deps import get_run_manager, get_store
from mycode_cli.server.run_manager import RunManager, RunState
from mycode_cli.sessions import SessionStore


class _CaptureAdapter:
    def __init__(self) -> None:
        self.messages: list[ConversationMessage] | None = None
        self.reasoning_effort: str | None = None
        self.legacy_max_tokens = False

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        self.messages = list(request.messages)
        self.reasoning_effort = request.reasoning_effort
        self.legacy_max_tokens = request.legacy_max_tokens
        yield MessageDone(
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
        )


# App serving and CORS


def test_app_lifespans_isolate_resources_and_persist_cancelled_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = ThreadEvent()

    class PartialAdapter(_CaptureAdapter):
        @override
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            yield TextDelta("partial reply")
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: PartialAdapter())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "first"))
    first_app = create_app(serve_web=False)
    second_app = create_app(serve_web=False)
    with TestClient(first_app) as first:
        response = first.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "hello"},
        )
        assert response.status_code == 200, response.text
        assert started.wait(2)
        runs = cast(RunManager, first_app.state.runs)
        store = cast(SessionStore, first_app.state.store)
        assert first.portal is not None
        state = first.portal.call(runs.get_run, response.json()["run"]["id"])
        assert state is not None
        assert state.task is not None

        monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "second"))
        with TestClient(second_app) as second:
            assert second_app.state.store is not store
            assert second_app.state.runs is not runs
            assert second.get("/api/sessions").json()["sessions"] == []
            assert [session["id"] for session in first.get("/api/sessions").json()["sessions"]] == ["s1"]
        assert state.status == "running"

    assert state.task.done()
    assert state.status == "cancelled"
    messages = store.load_raw_messages_sync("s1")
    assert messages[-1]["meta"]["stop_reason"] == "cancelled"
    assert messages[-1]["content"][0]["text"] == "partial reply"


@pytest.mark.parametrize(
    ("factory", "has_static", "expected_status"),
    [
        (create_app, True, 200),
        (create_app, False, 404),
        (create_api_app, True, 404),
    ],
)
def test_web_root_serves_packaged_assets_only_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory,
    has_static: bool,
    expected_status: int,
) -> None:
    static_dir = tmp_path if has_static else tmp_path / "missing"
    if has_static:
        (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("mycode_cli.server.app.web_static_path", lambda: static_dir)

    with TestClient(factory()) as client:
        response = client.get("/")

    assert response.status_code == expected_status


def test_packaged_web_app_does_not_enable_cors_by_default() -> None:
    with TestClient(create_app(serve_web=False)) as client:
        response = client.options(
            "/api/settings",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert "access-control-allow-origin" not in response.headers


def test_api_dev_app_allows_only_local_vite_cors() -> None:
    with TestClient(create_api_app()) as client:
        allowed = client.options(
            "/api/settings",
            headers={
                "Origin": "http://localhost:5173",
                "Access-Control-Request-Method": "GET",
            },
        )
        denied = client.options(
            "/api/settings",
            headers={
                "Origin": "https://example.com",
                "Access-Control-Request-Method": "GET",
            },
        )

    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-origin" not in denied.headers


# Chat API


@pytest.mark.parametrize("history", ["new", "empty", "timeline-only", "existing", "rewind"])
def test_chat_reads_only_required_history_and_preserves_replay_and_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str
) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    has_timeline = history in {"timeline-only", "existing", "rewind"}

    async def seed() -> None:
        if history in {"empty", "existing", "rewind"}:
            await store.create_session("s1", cwd=str(tmp_path))
        if has_timeline:
            await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "discarded"}]})
            await store.append_message("s1", {"role": "assistant", "content": [], "meta": {"cost": {"total": 0.25}}})
            await store.append_rewind("s1", 0)
            await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "kept"}]})
            await store.append_message(
                "s1",
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "answer"}],
                    "meta": {"cost": {"total": 0.5}},
                },
            )

    asyncio.run(seed())
    reads = 0
    original_load = TimelineStore.load_raw_messages_sync

    def load(timeline: TimelineStore, session_id: str) -> list[ConversationMessage | RewindMarker]:
        nonlocal reads
        reads += 1
        return original_load(timeline, session_id)

    monkeypatch.setattr(TimelineStore, "load_raw_messages_sync", load)
    payload: dict[str, object] = {
        "session_id": "s1",
        "cwd": str(tmp_path),
        "message": "follow-up",
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
    }
    if history == "rewind":
        payload["rewind_to"] = 0
    with TestClient(app) as client:
        response = client.post("/api/chat", json=payload)
        assert response.status_code == 200, response.text
        assert reads == (3 if history == "rewind" else 2)
        run_id = response.json()["run"]["id"]
        with client.stream("GET", f"/api/runs/{run_id}/stream") as stream:
            events = [json.loads(line[6:]) for line in stream.iter_lines() if line.startswith("data: {")]

    assert adapter.messages is not None
    *replayed, sent = adapter.messages
    assert [message["content"] for message in replayed] == (
        [[text_block("kept")], [text_block("answer")]] if has_timeline and history != "rewind" else []
    )
    notice, follow_up = sent["content"]
    assert notice["type"] == "text"
    assert notice["text"].startswith("<current_date>")
    assert follow_up == text_block("follow-up")
    usage = [event for event in events if event["type"] == "usage"]
    assert usage
    assert usage[-1].get("session_cost") == ({"total": 0.75} if has_timeline else None)


@pytest.mark.parametrize(
    ("payload", "location", "reason"),
    [
        pytest.param(
            {"message": "hi", "input": [{"type": "text", "text": "also hi"}]},
            ["body"],
            "message and input are mutually exclusive",
            id="two-inputs",
        ),
        pytest.param({"message": "   "}, ["body"], "message or input is required", id="blank"),
        pytest.param(
            {"input": [{"type": "image"}]}, ["body", "input", 0], "image input requires path or data", id="empty-image"
        ),
        pytest.param(
            {"input": [{"type": "text", "text": "x", "path": "a.py", "is_attachment": True}]},
            ["body", "input", 0],
            "text and path are mutually exclusive",
            id="two-text-sources",
        ),
        pytest.param(
            {"input": [{"type": "text", "path": "a.py"}]},
            ["body", "input", 0],
            "text block with path requires is_attachment",
            id="missing-attachment-flag",
        ),
    ],
)
def test_chat_request_shape_validation(payload: dict[str, object], location: list[str | int], reason: str) -> None:
    with TestClient(create_api_app()) as client:
        response = client.post("/api/chat", json=payload)

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == location
    assert reason in error["msg"]


def test_chat_with_a_bad_upload_does_not_create_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=tmp_path / "sessions")
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: RunManager()

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            json={
                "session_id": "new-session",
                "cwd": str(tmp_path),
                "message": None,
                "input": [{"type": "image", "data": "é"}],
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "image data is not valid base64"
    assert asyncio.run(store.load_session("new-session")) is None


def test_chat_skill_reference_reaches_provider_and_keeps_visible_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    skill_dir = tmp_path / ".mycode" / "skills" / "ui"
    skill_dir.mkdir(parents=True)
    skill_dir.joinpath("SKILL.md").write_text(
        "---\nname: ui\ndescription: Design interfaces.\n---\n\nReview the interface carefully.\n",
        encoding="utf-8",
    )
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    prompt = "Use /ui to polish this page"

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            json={
                "session_id": "skill-session",
                "cwd": str(tmp_path),
                "message": prompt,
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
            },
        )
        assert response.status_code == 200
        run_id = response.json()["run"]["id"]
        with client.stream("GET", f"/api/runs/{run_id}/stream") as stream:
            list(stream.iter_lines())
        session = client.get("/api/sessions/skill-session").json()

    assert adapter.messages is not None
    user_blocks = adapter.messages[0]["content"]
    _date_notice, skill_block, prompt_block = user_blocks
    assert skill_block["type"] == "text"
    assert prompt_block["type"] == "text"
    assert "Review the interface carefully." in skill_block["text"]
    assert "description: Design interfaces." not in skill_block["text"]
    assert prompt_block["text"] == prompt
    assert session["session"]["title"] == prompt


def test_chat_bounds_text_attachments_and_saves_large_uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    (tmp_path / "big.txt").write_text("".join(f"row {i}\n" for i in range(10_000)), encoding="utf-8")
    # One long line: smaller than the byte cap, but still not shown whole.
    upload = "{" + "x" * 5000 + "}"

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            json={
                "session_id": "s1",
                "cwd": str(tmp_path),
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "input": [
                    {"type": "text", "text": "check"},
                    {"type": "text", "path": "big.txt", "name": "big.txt", "is_attachment": True},
                    {"type": "text", "text": upload, "name": "data.json", "is_attachment": True},
                    {"type": "text", "text": "hello", "name": "small.txt", "is_attachment": True},
                ],
            },
        )
        assert response.status_code == 200, response.text
        with client.stream("GET", f"/api/runs/{response.json()['run']['id']}/stream") as stream:
            list(stream.iter_lines())

    assert adapter.messages is not None
    attachment_texts: list[str] = []
    for block in adapter.messages[0]["content"][2:]:
        assert block["type"] == "text"
        attachment_texts.append(block["text"])
    workspace_file, uploaded, small = attachment_texts
    assert f"of {tmp_path / 'big.txt'}. Use read with offset=2001 to continue." in workspace_file
    [saved] = (tmp_path / "sessions" / "s1" / "tool-output").iterdir()
    assert saved.read_text(encoding="utf-8") == upload
    assert str(saved) in uploaded
    assert small == '<file name="small.txt">\nhello\n</file>'


def test_chat_includes_media_within_the_limits_and_saves_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: SessionStore(data_dir=tmp_path / "sessions")
    app.dependency_overrides[get_run_manager] = lambda: runs
    image, long_pdf = image_bytes((4, 4)), pdf_bytes(MAX_PDF_PAGES + 1)
    (tmp_path / "blob.bin").write_bytes(b"\x00\xff")

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            json={
                "session_id": "s1",
                "cwd": str(tmp_path),
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "input": [
                    {"type": "text", "text": "check"},
                    {"type": "image", "data": b64encode(image).decode(), "name": "shot.png"},
                    {"type": "document", "data": b64encode(long_pdf).decode(), "name": "report.pdf"},
                    {"type": "text", "path": "blob.bin", "name": "blob.bin", "is_attachment": True},
                ],
            },
        )
        assert response.status_code == 200, response.text
        with client.stream("GET", f"/api/runs/{response.json()['run']['id']}/stream") as stream:
            list(stream.iter_lines())

    assert adapter.messages is not None
    included, uploaded, workspace_file = adapter.messages[0]["content"][2:]
    assert included == {
        "type": "image",
        "data": b64encode(image).decode(),
        "mime_type": "image/png",
        "name": "shot.png",
    }
    [saved] = (tmp_path / "sessions" / "s1" / "tool-output").iterdir()
    assert saved.read_bytes() == long_pdf
    for block, path in ((uploaded, saved), (workspace_file, tmp_path / "blob.bin")):
        assert block["type"] == "text"
        assert f"The file is at {path}." in block["text"]


@pytest.mark.parametrize(
    ("opt_in", "effort", "expected_status", "expected_effort"),
    [
        (True, "low", 200, "low"),
        (True, "auto", 200, None),
        (True, None, 200, None),
        (False, "low", 400, None),
        (True, "high", 400, None),
    ],
)
def test_chat_reasoning_effort(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    opt_in: bool,
    effort: str | None,
    expected_status: int,
    expected_effort: str | None,
) -> None:
    home = tmp_path / "home" / ".mycode"
    home.mkdir(parents=True)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(home))
    home.joinpath("config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "custom": {
                        "type": "openai_chat",
                        "api_key": "${XAI_API_KEY}",
                        "base_url": "https://api.x.ai/v1",
                        "supports_reasoning_effort": opt_in,
                        "models": {"grok-4.5": {"reasoning_efforts": ["low"]}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app.dependency_overrides[get_run_manager] = lambda: runs

    with TestClient(app) as client:
        # An endpoint that does not take effort offers none.
        provider_info = client.get("/api/config", params={"cwd": str(tmp_path)}).json()["providers"]["custom"]
        assert provider_info["reasoning_efforts"] == {"grok-4.5": ["low"] if opt_in else []}

        response = client.post(
            "/api/chat",
            json={
                "session_id": "effort-session",
                "cwd": str(tmp_path),
                "provider": "custom",
                "model": "grok-4.5",
                "message": "hi",
                "reasoning_effort": effort,
            },
        )
        assert response.status_code == expected_status
        if expected_status == 200:
            run_id = response.json()["run"]["id"]
            with client.stream("GET", f"/api/runs/{run_id}/stream") as stream:
                list(stream.iter_lines())
        else:
            assert "reasoning effort" in response.json()["detail"]

    assert adapter.reasoning_effort == expected_effort


def test_compact_request_matches_the_chat_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home" / ".mycode"
    home.mkdir(parents=True)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(home))
    home.joinpath("config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "custom": {
                        "type": "openai_chat",
                        "api_key": "${XAI_API_KEY}",
                        "base_url": "https://api.x.ai/v1",
                        "supports_reasoning_effort": True,
                        "models": {"grok-4.5": {"reasoning_efforts": ["low"]}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    requests: list[ProviderRequest] = []

    class _RecordingAdapter:
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            requests.append(request)
            yield MessageDone({"role": "assistant", "content": [{"type": "text", "text": "ok"}]})

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _RecordingAdapter())
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app.dependency_overrides[get_run_manager] = lambda: runs
    settings = {"provider": "custom", "model": "grok-4.5", "reasoning_effort": "low"}

    def finish(response: httpx2.Response) -> None:
        assert response.status_code == 200
        with client.stream("GET", f"/api/runs/{response.json()['run']['id']}/stream") as stream:
            list(stream.iter_lines())

    with TestClient(app) as client:
        finish(client.post("/api/chat", json={"session_id": "s1", "cwd": str(tmp_path), "message": "hi", **settings}))

        unsupported = client.post("/api/sessions/s1/compact", json={**settings, "reasoning_effort": "high"})
        assert unsupported.status_code == 400
        assert "reasoning effort" in unsupported.json()["detail"]

        finish(client.post("/api/sessions/s1/compact", json=settings))

    # Same system prompt, tools (the agent tool included) and effort, so the
    # summary request reuses the chat request's cached prefix. The output
    # limit follows each request's context.
    chat_request, summary_request = requests
    assert any(tool["name"] == "agent" for tool in chat_request.tools)
    assert replace(summary_request, messages=[], max_tokens=0) == replace(chat_request, messages=[], max_tokens=0)


def test_chat_legacy_max_tokens_reaches_provider_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home" / ".mycode"
    home.mkdir(parents=True)
    monkeypatch.setenv("TEST_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(home))
    home.joinpath("config.json").write_text(
        json.dumps(
            {
                "providers": {
                    "custom": {
                        "type": "openai_chat",
                        "api_key": "${TEST_API_KEY}",
                        "base_url": "https://compat.example/v1",
                        "legacy_max_tokens": True,
                        "models": {"some-model": {}},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app.dependency_overrides[get_run_manager] = lambda: runs

    with TestClient(app) as client:
        response = client.post(
            "/api/chat",
            json={
                "session_id": "legacy-max-tokens-session",
                "cwd": str(tmp_path),
                "provider": "custom",
                "model": "some-model",
                "message": "hi",
            },
        )
        assert response.status_code == 200
        run_id = response.json()["run"]["id"]
        with client.stream("GET", f"/api/runs/{run_id}/stream") as stream:
            list(stream.iter_lines())

    assert adapter.legacy_max_tokens is True


# Compact API


@pytest.mark.parametrize(("project_config", "expected"), [(None, 0.8), ({"compact_threshold": False}, 0.0)])
def test_config_reports_effective_compact_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project_config: dict[str, object] | None, expected: float
) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    project = tmp_path / "project"
    (project / ".mycode").mkdir(parents=True)
    if project_config is not None:
        (project / ".mycode" / "config.json").write_text(json.dumps(project_config), encoding="utf-8")

    with TestClient(create_api_app()) as client:
        config = client.get("/api/config", params={"cwd": str(project)}).json()

    assert config["compact_threshold"] == expected


@dataclass
class _GatedRun:
    """A chat run whose first provider request waits until finish()."""

    client: httpx2.AsyncClient
    store: SessionStore
    state: RunState
    release: asyncio.Event
    provider_inputs: list[ConversationMessage]

    async def finish(self) -> None:
        assert self.state.task is not None
        self.release.set()
        await self.state.task


@asynccontextmanager
async def _gated_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[_GatedRun]:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    started = asyncio.Event()
    release = asyncio.Event()
    provider_inputs: list[ConversationMessage] = []

    class GatedAdapter(_CaptureAdapter):
        @override
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            provider_inputs.append(request.messages[-1])
            if not started.is_set():
                started.set()
                await release.wait()
            async for event in super().stream_turn(request):
                yield event

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: GatedAdapter())
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        response = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "first"},
        )
        await asyncio.wait_for(started.wait(), 2)
        state = await cast(RunManager, app.state.runs).get_run(response.json()["run"]["id"])
        assert state is not None
        yield _GatedRun(client, cast(SessionStore, app.state.store), state, release, provider_inputs)


async def test_steer_and_queue_endpoints_reject_bad_input_and_finished_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client, state = run.client, run.state
        missing = await client.post("/api/runs/missing/steer", json={"message": "x", "input_id": "s1"})
        assert missing.status_code == 404
        missing_file = {"type": "image", "path": "missing.png", "is_attachment": True}
        rejected = await client.post(f"/api/runs/{state.id}/steer", json={"input": [missing_file], "input_id": "s2"})
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "file not found: missing.png"
        rejected = await client.post("/api/sessions/s1/queue", json={"input": [missing_file], "input_id": "q1"})
        assert rejected.status_code == 400

        await run.finish()
        late = await client.post(f"/api/runs/{state.id}/steer", json={"message": "late", "input_id": "s3"})
        assert late.status_code == 409
        assert late.json()["detail"]["run"]["status"] == "completed"
        idle = await client.post("/api/sessions/s1/queue", json={"message": "x", "input_id": "q2"})
        assert idle.status_code == 409


async def test_refused_steer_leaves_no_saved_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        await run.finish()
        upload = {"type": "text", "text": "row\n" * 10_000, "name": "rows.txt", "is_attachment": True}
        late = await run.client.post(f"/api/runs/{run.state.id}/steer", json={"input": [upload], "input_id": "s1"})

        assert late.status_code == 409
        assert not any((run.store.data_dir / "s1" / "tool-output").glob("upload-*"))


async def test_queue_endpoints_return_404_for_input_no_longer_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        for input_id in ("q1", "q2"):
            queued = await client.post("/api/sessions/s1/queue", json={"message": input_id, "input_id": input_id})
            assert queued.status_code == 200, queued.text

        assert (await client.delete("/api/sessions/s1/queue/q1")).status_code == 200
        assert (await client.delete("/api/sessions/s1/queue/q1")).status_code == 404
        assert (await client.post("/api/sessions/s1/queue/q2/steer")).status_code == 200
        assert (await client.post("/api/sessions/s1/queue/q2/steer")).status_code == 404
        await run.finish()


async def test_queued_turns_reach_the_catalog_only_when_the_run_takes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        before = await run.store.load_metadata("s1")
        queued = await asyncio.gather(
            *(client.post("/api/sessions/s1/queue", json={"message": f"q{i}", "input_id": f"q{i}"}) for i in range(5))
        )
        assert [response.status_code for response in queued] == [200] * 5
        for i in range(1, 5):
            assert (await client.delete(f"/api/sessions/s1/queue/q{i}")).status_code == 200
        assert await run.store.load_metadata("s1") == before
        await run.finish()

    after = await run.store.load_metadata("s1")
    assert before is not None
    assert after is not None
    assert after["updated_at"] > before["updated_at"]


async def test_steers_and_queue_are_delivered_and_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client, state = run.client, run.state
        steer = await client.post(f"/api/runs/{state.id}/steer", json={"message": "use sqlite", "input_id": "s1"})
        assert steer.status_code == 200, steer.text
        assert steer.json()["run"]["id"] == state.id
        for input_id in ("q1", "q2", "q3"):
            queued = await client.post("/api/sessions/s1/queue", json={"message": input_id, "input_id": input_id})
            assert queued.status_code == 200, queued.text
            assert queued.json()["run"]["id"] == state.id
        moved = await client.post("/api/sessions/s1/queue/q2/steer")
        assert moved.status_code == 200, moved.text
        assert moved.json()["run"]["id"] == state.id
        removed = await client.delete("/api/sessions/s1/queue/q3")
        assert removed.status_code == 200, removed.text
        assert removed.json()["run"]["id"] == state.id

        pending = (await client.get("/api/sessions/s1")).json()["pending"]
        assert [(item["content"][-1]["text"], item["meta"]) for item in pending["steers"]] == [
            ("use sqlite", {"input_id": "s1"}),
            ("q2", {"input_id": "q2"}),
        ]
        assert [item["meta"] for item in pending["queue"]] == [{"input_id": "q1"}]
        await run.finish()

    delivered = [event["message"] for event in state.events if event["type"] == "user_message"]
    assert [(message["meta"].get("steer"), message["meta"]["input_ids"]) for message in delivered] == [
        (True, ["s1", "q2"]),
        (None, ["q1"]),
    ]
    assert [message["content"] for message in delivered] == [
        [text_block("use sqlite"), text_block("q2")],
        [text_block("q1")],
    ]
    assert [message["content"] for message in run.provider_inputs[1:]] == [message["content"] for message in delivered]
    persisted = [message for message in run.store.load_raw_messages_sync("s1") if message["role"] == "user"]
    assert [message["meta"].get("input_ids") for message in persisted] == [None, ["s1", "q2"], ["q1"]]
    assert persisted[1]["meta"]["steer"] is True
    assert state.status == "completed"


def _seed_session(store: SessionStore, session_id: str, cwd: str) -> None:
    async def seed() -> None:
        await store.create_session(session_id, cwd=cwd)
        await store.append_message(session_id, {"role": "user", "content": [{"type": "text", "text": "hello"}]})
        await store.append_message(
            session_id,
            {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "meta": {"cost": {"total": 0.25}}},
        )

    asyncio.run(seed())


def test_compact_endpoint_persists_marker_without_synthetic_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(app) as client:
        missing = client.post("/api/sessions/missing/compact", json={})
        assert missing.status_code == 404

        response = client.post(
            "/api/sessions/s1/compact",
            json={"provider": "anthropic", "model": "claude-sonnet-4-6"},
        )
        assert response.status_code == 200
        run = response.json()["run"]
        assert run["kind"] == "compact"
        assert run["status"] == "running"

        with client.stream("GET", f"/api/runs/{run['id']}/stream") as stream:
            events = [
                json.loads(line[6:])
                for line in stream.iter_lines()
                if line.startswith("data:") and line != "data: [DONE]"
            ]
        assert [(event["type"], event["trigger"]) for event in events] == [("compact", "manual")]

        session = client.get("/api/sessions/s1").json()

        # Immediately repeating compact finds no new context.
        repeat = client.post("/api/sessions/s1/compact", json={})
        assert repeat.status_code == 400
        assert repeat.json()["detail"] == "nothing to compact"

    roles = [message["role"] for message in session["messages"]]
    assert roles == ["user", "assistant", "compact"]
    assert session["messages"][-1]["content"][0]["text"] == "ok"
    assert session["messages"][-1]["meta"]["trigger"] == "manual"
    assert session["active_run"] is None
    # The summary request replayed the seeded history for the requested model.
    assert adapter.messages is not None
    seeded = adapter.messages[0]["content"][0]
    assert seeded["type"] == "text"
    assert seeded["text"] == "hello"


def test_compact_endpoint_conflicts_and_cancel_write_no_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))

    class _HangingAdapter:
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            await asyncio.sleep(30)
            yield MessageDone({"role": "assistant", "content": []})

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _HangingAdapter())
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(app) as client:
        response = client.post("/api/sessions/s1/compact", json={})
        assert response.status_code == 200
        run = response.json()["run"]

        # While compacting: reconnect sees the compact run without an optimistic
        # turn, and both compact and chat starts conflict.
        session = client.get("/api/sessions/s1").json()
        assert session["active_run"]["kind"] == "compact"
        assert session["session_cost"] == {"total": 0.25}
        assert [message["role"] for message in session["messages"]] == ["user", "assistant"]

        conflict = client.post("/api/sessions/s1/compact", json={})
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["run"]["id"] == run["id"]

        chat_conflict = client.post("/api/chat", json={"session_id": "s1", "message": "hi"})
        assert chat_conflict.status_code == 409

        cancelled = client.post(f"/api/runs/{run['id']}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["run"]["status"] == "cancelled"

        session = client.get("/api/sessions/s1").json()

    assert [message["role"] for message in session["messages"]] == ["user", "assistant"]


def test_session_open_in_another_process_refuses_writes_until_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _CaptureAdapter())
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(app) as client:
        with store.lock("s1", "the terminal UI"):
            refused = [
                client.post("/api/chat", json={"session_id": "s1", "message": "hi"}),
                client.post("/api/sessions/s1/compact", json={}),
                client.delete("/api/sessions/s1"),
            ]
            # Reading needs no claim.
            session = client.get("/api/sessions/s1").json()

        for response in refused:
            assert response.status_code == 409
            assert response.json()["detail"]["message"].startswith("session s1 is in use by the terminal UI (pid ")
        assert [message["role"] for message in session["messages"]] == ["user", "assistant"]

        run = client.post("/api/chat", json={"session_id": "s1", "message": "hi"}).json()["run"]
        with client.stream("GET", f"/api/runs/{run['id']}/stream") as stream:
            list(stream.iter_lines())

        # The finished run released its claim.
        with store.lock("s1", "the terminal UI"):
            pass


# Sessions API


def test_session_load_returns_persisted_costs_from_one_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")

    async def seed() -> None:
        await store.create_session("s1", cwd=str(tmp_path))
        await store.append_message("s1", {"role": "compact", "content": [], "meta": {"cost": {"total": 0.03}}})
        await store.append_rewind("s1", 0)
        await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "hi"}]})
        await store.append_message(
            "s1",
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "meta": {
                    "provider": "p",
                    "model": "m",
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                    "cost": {"input": 0.01, "output": 0.01, "total": 0.02},
                },
            },
        )
        await store.append_message(
            "s1",
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "meta": {"provider": "unknown", "model": "unknown", "usage": {"input_tokens": 10, "output_tokens": 5}},
            },
        )

    asyncio.run(seed())
    reads = 0
    original_load = store.load_raw_messages_sync

    def load(session_id: str) -> list[ConversationMessage | RewindMarker]:
        nonlocal reads
        reads += 1
        return original_load(session_id)

    monkeypatch.setattr(store, "load_raw_messages_sync", load)
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: RunManager()

    with TestClient(app) as client:
        payload = client.get("/api/sessions/s1").json()
        assert reads == 1
        missing = client.get("/api/sessions/missing").json()
        assert (missing["session"], missing["jobs"]) == (None, [])
        assert reads == 1

    user_message, priced, unpriced = payload["messages"]
    assert "cost" not in (user_message.get("meta") or {})
    assert priced["meta"]["cost"] == pytest.approx({"input": 0.01, "output": 0.01, "total": 0.02})
    assert "cost" not in unpriced["meta"]
    assert payload["session_usage"] == {"input_tokens": 20, "output_tokens": 10}
    assert payload["session_cost"] == pytest.approx({"total": 0.05})


async def test_running_session_uses_snapshot_cost_after_usage_eviction_then_loads_final_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_EVENT_BUFFER_SIZE", 1)
    app = create_api_app()
    async with app.router.lifespan_context(app):
        store = cast(SessionStore, app.state.store)
        runs = cast(RunManager, app.state.runs)
        await store.create_session("s1", cwd=str(tmp_path))
        await store.append_message("s1", {"role": "assistant", "content": [], "meta": {"cost": {"total": 0.25}}})
        data = await store.load_session("s1")
        assert data is not None
        ready = asyncio.Event()
        release = asyncio.Event()

        class StreamingAgent(FakeAgent):
            def cancel(self) -> None:
                release.set()

            async def acompact(self) -> ConversationMessage:
                raise NotImplementedError

            async def achat(
                self, user_input: str | ConversationMessage, *, on_persist: PersistCallback | None = None
            ) -> AsyncGenerator[Event, None]:
                assert isinstance(user_input, dict)
                await store.append_message("s1", user_input)
                yield UsageEvent(turn_cost={"total": 0.5}, context_tokens=None, turn_usage={}, turn_duration_ms=None)
                yield TextEvent(delta="answer")
                ready.set()
                await release.wait()
                await store.append_message(
                    "s1",
                    {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "answer"}],
                        "meta": {"cost": {"total": 0.5}},
                    },
                )

        run = await runs.start_run(
            cwd="/work",
            session_id="s1",
            user_message={"role": "user", "content": [{"type": "text", "text": "question"}]},
            base_messages=data["messages"],
            session_base=data["totals"],
            agent=StreamingAgent(),
        )
        await asyncio.wait_for(ready.wait(), 2)
        state = await runs.get_run(run["id"])
        assert state is not None
        assert state.task is not None
        reads = 0
        original_load = store.load_raw_messages_sync

        def load(session_id: str) -> list[ConversationMessage | RewindMarker]:
            nonlocal reads
            reads += 1
            return original_load(session_id)

        monkeypatch.setattr(store, "load_raw_messages_sync", load)
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
            active = (await client.get("/api/sessions/s1")).json()
            assert reads == 0
            assert active["session_cost"] == {"total": 0.75}
            assert active["active_run"]["id"] == run["id"]
            assert [event["type"] for event in active["pending_events"]] == ["text"]
            assert active["messages"][-1]["content"][0]["text"] == "question"

            release.set()
            await state.task
            finished = (await client.get("/api/sessions/s1")).json()
            assert reads == 1
            assert finished["active_run"] is None
            assert finished["session_cost"] == active["session_cost"]
            assert finished["messages"][-1]["content"][0]["text"] == "answer"


async def test_session_read_serializes_with_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    app = create_api_app()
    async with app.router.lifespan_context(app):
        store = cast(SessionStore, app.state.store)
        runs = cast(RunManager, app.state.runs)
        await store.create_session("s1", cwd=str(tmp_path))
        await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "original"}]})
        reading = asyncio.Event()
        release_read = asyncio.Event()
        delete_requested = asyncio.Event()
        delete_started = asyncio.Event()
        original_load = store.load_session
        original_delete = store.delete_session

        async def load(session_id: str):
            reading.set()
            await release_read.wait()
            return await original_load(session_id)

        async def delete(session_id: str) -> None:
            delete_started.set()
            await original_delete(session_id)

        async def manager(request: Request) -> RunManager:
            if request.method != "GET":
                delete_requested.set()
            return runs

        monkeypatch.setattr(store, "load_session", load)
        monkeypatch.setattr(store, "delete_session", delete)
        app.dependency_overrides[get_run_manager] = manager
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
            read = asyncio.create_task(client.get("/api/sessions/s1"))
            await asyncio.wait_for(reading.wait(), 2)
            deleting = asyncio.create_task(client.delete("/api/sessions/s1"))
            try:
                await asyncio.wait_for(delete_requested.wait(), 2)
                assert not delete_started.is_set()
            finally:
                release_read.set()
                before, changed = await asyncio.gather(read, deleting)
            assert before.json()["messages"][0]["content"][0]["text"] == "original"
            assert changed.status_code == 200
            after = (await client.get("/api/sessions/s1")).json()
            assert after["messages"] == []
            assert after["session_usage"] is None
            assert after["session_cost"] is None


def test_session_search_endpoint_reports_running_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionStore(data_dir=tmp_path / "sessions")

    async def seed() -> None:
        await store.create_session("s1", cwd=str(tmp_path))
        await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "find the Needle"}]})

    asyncio.run(seed())
    runs = RunManager()

    async def has_active_run(session_id: str) -> bool:
        return session_id == "s1"

    monkeypatch.setattr(runs, "has_active_run", has_active_run)
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs

    with TestClient(app) as client:
        response = client.get("/api/sessions/search", params={"q": "needle"})
        assert client.get("/api/sessions/search").status_code == 422

    [result] = response.json()["results"]
    assert result["session"]["id"] == "s1"
    assert result["session"]["is_running"] is True
    assert result["snippet"] == {"before": "find the ", "match": "Needle", "after": ""}


# Background job results


def _background_call(tool_use_id: str, gate: Path) -> ConversationMessage:
    """An assistant turn starting a background command that exits 2 once ``gate`` exists."""

    command = f"while [ ! -e {shlex.quote(str(gate))} ]; do sleep 0.02; done; echo finished; exit 2"
    return {
        "role": "assistant",
        "content": [
            {"type": "tool_use", "id": tool_use_id, "name": "bash", "input": {"command": command, "background": True}}
        ],
        "meta": {"stop_reason": "tool_use"},
    }


def _reply(text: str) -> ConversationMessage:
    return {"role": "assistant", "content": [{"type": "text", "text": text}]}


def _job_calls(message: ConversationMessage) -> list[str | None]:
    return [((block.get("meta") or {}).get("job") or {}).get("tool_use_id") for block in message.get("content") or []]


class _ScriptedAdapter:
    """Answers each provider request with the next reply; request ``hold`` waits for ``release``."""

    def __init__(self, *replies: ConversationMessage, hold: int | None = None) -> None:
        self.replies = replies
        self.requests: list[list[ConversationMessage]] = []
        self.hold = hold
        self.held = asyncio.Event()
        self.release = asyncio.Event()

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        index = len(self.requests)
        self.requests.append(copy.deepcopy(list(request.messages)))
        if index == self.hold:
            self.held.set()
            await self.release.wait()
        yield MessageDone(copy.deepcopy(self.replies[index]))


@dataclass
class _JobApp:
    client: httpx2.AsyncClient
    runs: RunManager
    store: SessionStore
    cwd: Path
    last_chat: dict[str, Any] = field(default_factory=dict)

    @property
    def jobs(self) -> BackgroundJobs:
        return self.runs.jobs_for("s1")

    async def chat(self, message: str, **extra: object) -> RunState:
        payload = {"session_id": "s1", "cwd": str(self.cwd), "provider": "anthropic", "message": message, **extra}
        response = await self.client.post("/api/chat", json=payload)
        assert response.status_code == 200, response.text
        self.last_chat = response.json()
        state = await self.runs.get_run(self.last_chat["run"]["id"])
        assert state is not None
        return state

    async def wait(self, state: RunState) -> None:
        assert state.task is not None
        await state.task

    async def finish_job(self, gate: Path, tool_use_id: str = "toolu_bg") -> None:
        """Let a live job exit and wait until its result was handed to the registry."""

        [job] = [job for job in self.jobs.jobs if job.tool_use_id == tool_use_id]
        gate.touch()
        await asyncio.wait_for(job.task, 5)

    async def next_event(self, events: asyncio.Queue[dict[str, Any]], event_type: str) -> dict[str, Any]:
        """Drain ``events`` up to and including the next one of ``event_type``."""

        while (event := await asyncio.wait_for(events.get(), 5))["type"] != event_type:
            pass
        return event


@asynccontextmanager
async def _job_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: object, *, permission: str = "yolo"
) -> AsyncGenerator[_JobApp]:
    home = tmp_path / "home"
    home.mkdir()
    # Background commands here are compound shell commands.
    (home / "config.json").write_text(json.dumps({"permission": permission}), encoding="utf-8")
    monkeypatch.setenv("MYCODE_HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    # New subagents are named child_a, child_b, ... in start order, never after their call.
    names = (f"child_{letter}" for letter in string.ascii_lowercase)
    monkeypatch.setattr("mycode_cli.agent_tool.uuid4", lambda: SimpleNamespace(hex=next(names)))
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        yield _JobApp(client, cast(RunManager, app.state.runs), cast(SessionStore, app.state.store), tmp_path)


async def test_result_after_the_turn_wakes_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("saw it"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first = await app.chat("build in the background")
        await app.wait(first)
        [job] = app.jobs.jobs
        [info] = (await app.client.get("/api/sessions/s1")).json()["jobs"]
        assert (info["id"], info["tool_use_id"], info["name"]) == (job.id, "toolu_bg", "bash")
        assert (info["label"], info["pid"]) == (job.label, job.pid)
        assert datetime.fromisoformat(info["started_at"]).tzinfo is not None
        await app.finish_job(gate)

        published = [events.get_nowait() for _ in range(events.qsize())]
        # Jobs are announced beside runs. A job ends once its result is handed over, so the
        # wake it triggers is announced first.
        wake_id = published[-2]["run"]["id"]
        assert [
            (event["type"], event.get("run", {}).get("id", event.get("job", {}).get("tool_use_id")))
            for event in published
        ] == [
            ("run_started", first.id),
            ("job_started", "toolu_bg"),
            ("run_finished", first.id),
            ("run_started", wake_id),
            ("job_finished", "toolu_bg"),
        ]
        assert published[1] == {"type": "job_started", "session_id": "s1", "job": info}
        assert published[4] == {"type": "job_finished", "session_id": "s1", "job": info}
        wake = await app.runs.get_run(wake_id)
        assert wake is not None
        await app.wait(wake)
        session = (await app.client.get("/api/sessions/s1")).json()
        assert app.jobs.pending == []

    assert wake.wake is True
    assert wake.status == "completed"
    assert len(adapter.requests) == 3
    wake_input = adapter.requests[2][-1]
    assert wake_input["role"] == "user"
    assert _job_calls(wake_input) == ["toolu_bg"]
    persisted = [
        m for m in app.store.load_raw_messages_sync("s1") if m["role"] != "rewind" and _job_calls(m) == ["toolu_bg"]
    ]
    assert [m["content"][0]["meta"]["job"]["exit_code"] for m in persisted] == [2]
    assert session["active_run"] is None
    assert session["jobs"] == []
    assert [_job_calls(m) for m in session["messages"]].count(["toolu_bg"]) == 1


async def test_result_during_the_turn_arrives_as_a_steer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("working"), _reply("noted"), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        run = await app.chat("build in the background")
        await asyncio.wait_for(adapter.held.wait(), 5)
        await app.finish_job(gate)
        pending = (await app.client.get("/api/sessions/s1")).json()["pending"]
        adapter.release.set()
        await app.wait(run)
        assert await app.runs.get_active_run("s1") is None
        assert app.jobs.pending == []

    # Not restorable user input while it waits for the step boundary.
    assert pending == {"steers": [], "queue": []}
    assert run.status == "completed"
    assert len(adapter.requests) == 3
    [steer] = [
        m for m in app.store.load_raw_messages_sync("s1") if m["role"] != "rewind" and _job_calls(m) == ["toolu_bg"]
    ]
    assert steer["meta"]["steer"] is True
    assert steer["meta"]["input_ids"] == []
    assert adapter.requests[2][-1]["content"] == steer["content"]


async def test_stop_holds_the_result_for_the_next_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("unused"), _reply("both seen"), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        first = await app.chat("build in the background")
        await asyncio.wait_for(adapter.held.wait(), 5)
        cancelled = await app.client.post(f"/api/runs/{first.id}/cancel")
        assert cancelled.json()["run"]["status"] == "cancelled"
        await app.finish_job(gate)

        idle = (await app.client.get("/api/sessions/s1")).json()
        assert idle["active_run"] is None
        assert app.jobs.suspended is True
        assert _job_calls(build_message("user", app.jobs.pending)) == ["toolu_bg"]

        second = await app.chat("what happened?")
        assert app.jobs.suspended is False
        await app.wait(second)
        assert app.jobs.pending == []

    # The client learns from the response that its message carried the result.
    assert _job_calls(app.last_chat["message"]) == ["toolu_bg", None]
    user_turn = app.store.load_raw_messages_sync("s1")[-2]
    assert _job_calls(user_turn) == ["toolu_bg", None]
    assert user_turn["content"][1]["text"] == "what happened?"
    assert len(adapter.requests) == 3


async def test_a_wake_that_cannot_start_holds_the_result_for_the_next_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("seen"))

    # The last step before the run starts; failing it exercises the whole preparation.
    async def failing_totals(*_: object) -> None:
        raise OSError("disk gone")

    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        await app.wait(await app.chat("build in the background"))
        load_totals = SessionStore.load_totals
        monkeypatch.setattr(SessionStore, "load_totals", failing_totals)
        await app.finish_job(gate)
        assert await app.runs.get_active_run("s1") is None
        assert app.jobs.suspended is True
        assert app.jobs.in_flight == set()
        assert _job_calls(build_message("user", app.jobs.pending)) == ["toolu_bg"]

        monkeypatch.setattr(SessionStore, "load_totals", load_totals)
        await app.wait(await app.chat("what happened?"))
        assert app.jobs.pending == []

    assert _job_calls(app.last_chat["message"]) == ["toolu_bg", None]
    assert len(adapter.requests) == 3


async def test_a_wake_leaves_a_result_that_arrived_during_it_to_the_next_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_a, gate_b = tmp_path / "a", tmp_path / "b"
    adapter = _ScriptedAdapter(
        _background_call("toolu_a", gate_a),
        _background_call("toolu_b", gate_b),
        _reply("both started"),
        _reply("saw a"),
        _reply("saw b"),
        hold=3,
    )
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        await app.wait(await app.chat("build two things"))
        await app.finish_job(gate_a, "toolu_a")
        await asyncio.wait_for(adapter.held.wait(), 5)
        wake_a = await app.runs.get_active_run("s1")
        assert wake_a is not None
        assert wake_a.wake is True
        # B finishes while the wake runs, but its delivery waits for the session lock.
        async with app.runs.session_operation("s1"):
            gate_b.touch()
            async with asyncio.timeout(5):
                while "toolu_b" not in _job_calls(build_message("user", app.jobs.pending)):  # noqa: ASYNC110
                    await asyncio.sleep(0.02)
            adapter.release.set()
            while (await app.next_event(events, "run_finished"))["run"]["id"] != wake_a.id:
                pass
            assert app.jobs.suspended is False
        wake_b = await app.runs.get_run((await app.next_event(events, "run_started"))["run"]["id"])
        assert wake_b is not None
        await app.wait(wake_b)
        assert app.jobs.pending == []

    assert wake_b.wake is True
    assert [_job_calls(request[-1]) for request in adapter.requests[3:]] == [["toolu_a"], ["toolu_b"]]


async def test_rewind_and_delete_kill_live_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "never"
    adapter = _ScriptedAdapter(
        _background_call("toolu_a", gate),
        _reply("started a"),
        _background_call("toolu_b", gate),
        _reply("started b"),
    )
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        first = await app.chat("start a")
        await app.wait(first)
        [job_a] = app.jobs.jobs

        second = await app.chat("start b instead", rewind_to=0)
        assert job_a.task.cancelled()
        assert app.jobs.pending == []
        await app.wait(second)
        [job_b] = app.jobs.jobs

        deleted = await app.client.delete("/api/sessions/s1")
        assert deleted.status_code == 200, deleted.text
        assert job_b.task.cancelled()


async def test_stopping_a_job_still_delivers_its_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "never"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("it was killed"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        await app.wait(await app.chat("build in the background"))
        [job] = app.jobs.jobs

        stopped = await app.client.delete(f"/api/sessions/s1/jobs/{job.id}")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"status": "ok"}
        await asyncio.wait_for(job.task, 5)
        wake = await app.runs.get_active_run("s1")
        assert wake is not None
        await app.wait(wake)

        again = await app.client.delete(f"/api/sessions/s1/jobs/{job.id}")
        unknown_job = await app.client.delete("/api/sessions/s1/jobs/job_missing")
        unknown_session = await app.client.delete(f"/api/sessions/nope/jobs/{job.id}")

    assert wake.wake is True
    assert wake.status == "completed"
    [persisted] = [
        m for m in app.store.load_raw_messages_sync("s1") if m["role"] != "rewind" and _job_calls(m) == ["toolu_bg"]
    ]
    assert persisted["content"][0]["meta"]["job"]["exit_code"] < 0
    for response in (again, unknown_job, unknown_session):
        assert response.status_code == 404
        assert response.json()["detail"] == "background job not found"


async def test_events_stream_announces_run_start_and_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _CaptureAdapter())
    app = create_api_app()
    async with app.router.lifespan_context(app):
        runs = cast(RunManager, app.state.runs)
        subscribed = asyncio.Event()
        subscribe = runs.subscribe

        @asynccontextmanager
        async def observed_subscribe() -> AsyncGenerator[asyncio.Queue[dict[str, object]]]:
            async with subscribe() as queue:
                subscribed.set()
                yield queue

        monkeypatch.setattr(runs, "subscribe", observed_subscribe)
        # Both ASGI test clients buffer whole responses; drive the endless stream directly.
        disconnect = asyncio.Event()
        requested = False
        body: asyncio.Queue[bytes] = asyncio.Queue()
        headers: list[tuple[bytes, bytes]] = []

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers.extend(message["headers"])
            elif message["type"] == "http.response.body":
                body.put_nowait(message.get("body", b""))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/api/events",
            "raw_path": b"/api/events",
            "root_path": "",
            "query_string": b"",
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "state": {},
        }
        stream = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(subscribed.wait(), 5)
        # The stream opens with a comment, before any event, so a client
        # behind a proxy that holds the headers until the body starts connects now.
        assert await asyncio.wait_for(body.get(), 5) == b": connected\n\n"

        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
            response = await client.post(
                "/api/chat",
                json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "hi"},
            )
        run_id = response.json()["run"]["id"]

        text = ""
        events: list[dict[str, object]] = []
        while len(events) < 2:
            text += (await asyncio.wait_for(body.get(), 5)).decode()
            *frames, text = text.split("\n\n")
            events += [json.loads(frame.removeprefix("data: ")) for frame in frames]
        disconnect.set()
        await asyncio.wait_for(stream, 5)

    assert (b"content-type", b"text/event-stream; charset=utf-8") in headers
    assert [(event["type"], event["session_id"]) for event in events] == [("run_started", "s1"), ("run_finished", "s1")]
    started, finished = (cast(dict[str, object], event["run"]) for event in events)
    assert (started["id"], started["status"], started["kind"]) == (run_id, "running", "chat")
    assert (finished["id"], finished["status"]) == (run_id, "completed")
    assert "seq" not in events[0]


async def test_result_arriving_while_a_request_holds_the_session_is_delivered_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _job_app(tmp_path, monkeypatch, _ScriptedAdapter(_reply("ok"))) as app:
        # A first request installs this session's delivery.
        await app.wait(await app.chat("hi"))
        block = text_block(
            "done",
            meta={"job": {"id": "job_x", "tool_use_id": "toolu_x", "name": "bash", "label": "x", "exit_code": 0}},
        )

        async with app.runs.subscribe() as events, app.runs.session_operation("s1"):
            notifying = asyncio.create_task(app.jobs.notify(block))
            await asyncio.sleep(0)
            # What POST /api/chat does under the lock: the result rides on the user's message.
            assert app.jobs.take_pending() == [block]
        await asyncio.wait_for(notifying, 5)

        assert app.jobs.pending == [block]
        assert app.jobs.in_flight == {"job_x"}
        assert events.empty()
        assert await app.runs.get_active_run("s1") is None


async def test_wake_whose_message_fails_to_commit_suspends_and_keeps_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("unused"))
    append = TimelineStore.append_message

    async def failing_append(self: TimelineStore, session_id: str, message: ConversationMessage) -> None:
        if _job_calls(message) == ["toolu_bg"]:
            raise OSError("disk full")
        await append(self, session_id, message)

    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        await app.wait(await app.chat("build in the background"))
        monkeypatch.setattr(TimelineStore, "append_message", failing_append)
        await app.finish_job(gate)

        published = [events.get_nowait() for _ in range(events.qsize())]
        [wake_started] = [event for event in published[2:] if event["type"] == "run_started"]
        wake = await app.runs.get_run(wake_started["run"]["id"])
        assert wake is not None
        await app.wait(wake)
        later = [events.get_nowait() for _ in range(events.qsize())]
        assert app.jobs.suspended is True
        assert _job_calls(build_message("user", app.jobs.pending)) == ["toolu_bg"]
        assert app.jobs.in_flight == set()

    assert wake.status == "failed"
    assert [event["type"] for event in later] == ["run_finished"]
    assert len(adapter.requests) == 2


# Subagents


def _call(tool_use_id: str, name: str, tool_input: dict[str, Any], cost: float) -> ConversationMessage:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tool_use_id, "name": name, "input": tool_input}],
        "meta": {"stop_reason": "tool_use", "cost": {"total": cost}},
    }


def _priced_reply(text: str, cost: float) -> ConversationMessage:
    return {"role": "assistant", "content": [{"type": "text", "text": text}], "meta": {"cost": {"total": cost}}}


def _delegate(cost: float = 0.01) -> ConversationMessage:
    """A parent turn whose call ``toolu_agent`` starts a blocking subagent."""

    return _call("toolu_agent", "agent", {"description": "Find things", "prompt": "look around"}, cost)


async def _next_run_event(runs: RunManager, run_id: str, event_type: str) -> dict[str, Any]:
    async with asyncio.timeout(5):
        async for event in runs.stream_events(run_id, 0):
            if event["type"] == event_type:
                return event
    raise AssertionError(f"{event_type!r} never emitted")


async def test_blocking_agent_runs_as_a_child_run_of_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _ScriptedAdapter(
        _delegate(0.01),
        # The child writes a file, which the parent's user must allow.
        _call("toolu_write", "bash", {"command": f"echo hi > {tmp_path / 'out.txt'}"}, 0.02),
        _priced_reply("found it", 0.03),
        _priced_reply("done", 0.1),
        hold=2,
    )
    async with (
        _job_app(tmp_path, monkeypatch, adapter, permission="safe") as app,
        app.runs.subscribe() as published,
    ):
        parent = await app.chat("delegate")
        request = await _next_run_event(app.runs, parent.id, "permission_request")
        decided = await app.client.post(
            f"/api/runs/{parent.id}/decide", json={"request_id": request["request_id"], "decision": "allow"}
        )
        assert decided.status_code == 200, decided.text
        await asyncio.wait_for(adapter.held.wait(), 5)
        running = (await app.client.get("/api/sessions/s1/agents/child_a")).json()
        parent_running = (await app.client.get("/api/sessions/s1")).json()
        adapter.release.set()
        await app.wait(parent)
        finished = (await app.client.get("/api/sessions/s1/agents/child_a")).json()
        session = (await app.client.get("/api/sessions/s1")).json()
        lifecycle = [
            (event["type"], event["session_id"], event["run"]["kind"])
            for event in (published.get_nowait() for _ in range(published.qsize()))
            if event["type"].startswith("run_")
        ]

    # The child's request waits on the parent's run and names the child.
    assert (request["tool_use_id"], request["tool_name"], request["agent"]) == ("toolu_write", "bash", "Find things")
    assert (tmp_path / "out.txt").read_text() == "hi\n"
    assert lifecycle == [
        ("run_started", "s1", "chat"),
        ("run_started", "s1/child_a", "agent"),
        ("run_finished", "s1/child_a", "agent"),
        ("run_finished", "s1", "chat"),
    ]

    # A reconnecting parent learns which child the running call started.
    [announced, *_] = [event for event in parent_running["pending_events"] if event["type"] == "tool_output"]
    assert (announced["tool_use_id"], announced["metadata"]) == (
        "toolu_agent",
        {"session_id": "child_a", "background": False},
    )

    # While its turn runs, the child's snapshot overlays its own run.
    assert running["active_run"]["kind"] == "agent"
    assert running["active_run"]["session_id"] == "s1/child_a"
    assert {key: running["session"][key] for key in ("id", "description", "provider", "permission")} == {
        "id": "child_a",
        "description": "Find things",
        "provider": "anthropic",
        "permission": "safe",
    }
    assert "last" not in running["session"]
    assert [message["role"] for message in running["messages"]] == ["user", "assistant", "user"]
    assert running["messages"][0]["content"] == [{"type": "text", "text": "look around"}]
    assert running["session_cost"] == pytest.approx({"total": 0.02})
    assert running["jobs"] == []

    assert finished["active_run"] is None
    assert finished["session"]["last"]["status"] == "completed"
    assert [message["role"] for message in finished["messages"]] == ["user", "assistant", "user", "assistant"]
    assert finished["session_cost"] == pytest.approx({"total": 0.05})
    assert finished["pending"] == {"steers": [], "queue": []}
    assert finished["jobs"] == []

    # The parent's live totals take the child's spend from the agent result.
    [agent_done] = [event for event in parent.events if event["type"] == "tool_done"]
    assert agent_done["tool_use_id"] == "toolu_agent"
    assert agent_done["metadata"]["session_id"] == "child_a"
    assert agent_done["metadata"]["cost"] == pytest.approx({"total": 0.05})
    assert [event for event in parent.events if event["type"] == "usage"][-1]["session_cost"] == pytest.approx(
        {"total": 0.16}
    )
    assert session["session_cost"] == pytest.approx({"total": 0.16})


async def test_stopping_the_parent_stops_its_blocking_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(_delegate(), _priced_reply("unused", 0.03), _priced_reply("unused", 0.1), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as published:
        parent = await app.chat("delegate")
        await asyncio.wait_for(adapter.held.wait(), 5)
        cancelled = await app.client.post(f"/api/runs/{parent.id}/cancel")
        child = (await app.client.get("/api/sessions/s1/agents/child_a")).json()
        finished = [
            event["run"]
            for event in (published.get_nowait() for _ in range(published.qsize()))
            if event["type"] == "run_finished"
        ]

    assert cancelled.json()["run"]["status"] == "cancelled"
    assert [(run["session_id"], run["status"]) for run in finished] == [
        ("s1/child_a", "cancelled"),
        ("s1", "cancelled"),
    ]
    assert child["session"]["last"]["status"] == "cancelled"
    [agent_done] = [event for event in parent.events if event["type"] == "tool_done"]
    assert agent_done["tool_use_id"] == "toolu_agent"
    assert agent_done["is_error"] is True
    assert agent_done["output"].endswith(
        "error: cancelled by the user after 0 tool calls; the agent's transcript is kept, "
        'continue it with resume="child_a"'
    )


async def test_steering_a_subagent_run_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(_delegate(), _priced_reply("found it", 0.03), _priced_reply("done", 0.1), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        parent = await app.chat("delegate")
        await asyncio.wait_for(adapter.held.wait(), 5)
        child = await app.runs.get_active_run("s1/child_a")
        assert child is not None
        refused = await app.client.post(f"/api/runs/{child.id}/steer", json={"message": "x", "input_id": "s1"})
        adapter.release.set()
        await app.wait(parent)

    assert child.kind == "agent"
    assert refused.status_code == 409
    assert refused.json()["detail"]["message"] == "run is not a chat"


async def test_agent_snapshot_validates_and_finds_the_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _job_app(tmp_path, monkeypatch, _ScriptedAdapter()) as app:
        missing = await app.client.get("/api/sessions/s1/agents/child_missing")
        # Created by the child lock before agent.json is written.
        (app.store.agents_dir("s1") / "child_starting").mkdir(parents=True)
        starting = await app.client.get("/api/sessions/s1/agents/child_starting")
        # Hand-edited, without the fields its readers use.
        edited = app.store.agents_dir("s1") / "child_edited"
        edited.mkdir()
        (edited / "agent.json").write_text(json.dumps({"description": "d", "provider": "p", "model": "m"}))
        malformed = await app.client.get("/api/sessions/s1/agents/child_edited")
        invalid = await app.client.get("/api/sessions/s1/agents/bad.id")

    assert missing.status_code == 404
    assert starting.status_code == 404
    assert malformed.status_code == 404
    assert invalid.status_code == 422


async def test_log_route_streams_logs_and_follows_live_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _job_app(tmp_path, monkeypatch, _ScriptedAdapter()) as app:
        logs = app.store.tool_output_dir("s1")
        logs.mkdir(parents=True)
        (logs / "bash-job_done.log").write_bytes(b"line 1\nline 2\n")

        whole = await app.client.get("/api/sessions/s1/logs/job_done")
        tail = await app.client.get("/api/sessions/s1/logs/job_done", params={"after": 7})
        refused = [
            await app.client.get(path) for path in ("/api/sessions/s1/logs/job_missing", "/api/sessions/s1/logs/bad.id")
        ]

        live = logs / "bash-job_live.log"
        live.write_bytes(b"first\n")
        exited = asyncio.Event()

        async def run() -> None:
            await exited.wait()

        app.jobs.add(
            BackgroundJob(
                id="job_live",
                tool_use_id="toolu_live",
                name="bash",
                label="tail",
                started_at="",
                task=asyncio.create_task(run()),
                kill=exited.set,
                pid=1,
            )
        )
        following = asyncio.create_task(app.client.get("/api/sessions/s1/logs/job_live"))
        await asyncio.sleep(0.3)
        assert not following.done()
        with live.open("ab") as log:
            log.write(b"second\n")
        exited.set()
        followed = await asyncio.wait_for(following, 5)

    assert (whole.status_code, whole.text) == (200, "line 1\nline 2\n")
    assert whole.headers["content-type"].startswith("text/plain")
    assert tail.text == "line 2\n"
    assert [response.status_code for response in refused] == [404, 422]
    assert followed.text == "first\nsecond\n"


class _SessionAdapter:
    """Answers each session's requests with its next reply; a ``None`` reply waits until the run is stopped."""

    def __init__(self, **replies: list[ConversationMessage | None]) -> None:
        self.replies = replies
        self.requests: dict[str, list[list[ConversationMessage]]] = {}

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        assert request.session_id is not None
        self.requests.setdefault(request.session_id, []).append(copy.deepcopy(list(request.messages)))
        reply = self.replies[request.session_id].pop(0)
        if reply is None:
            # Stopping the run cancels the request.
            await asyncio.Event().wait()
        else:
            yield MessageDone(copy.deepcopy(reply))


def _background_agent(tool_use_id: str) -> ConversationMessage:
    """A parent turn whose call ``tool_use_id`` starts a background subagent."""

    return _call(
        tool_use_id, "agent", {"description": "Find things", "prompt": "look around", "background": True}, 0.01
    )


async def test_a_resume_issued_with_a_background_resume_steers_the_same_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    both = _call(
        "toolu_again",
        "agent",
        {"description": "Again", "prompt": "again", "resume": "child_a", "background": True},
        0.01,
    )
    both["content"].append(
        {
            "type": "tool_use",
            "id": "toolu_more",
            "name": "agent",
            "input": {"description": "More", "prompt": "also this", "resume": "child_a"},
        }
    )
    adapter = _SessionAdapter(
        s1=[
            _delegate(),
            _priced_reply("delegated", 0.01),
            both,
            _priced_reply("waiting", 0.01),
            _priced_reply("saw it", 0.01),
        ],
        child_a=[_priced_reply("one", 0.02), _priced_reply("first", 0.02), _priced_reply("second", 0.02)],
    )
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as published:
        await app.wait(await app.chat("delegate"))
        parent = await app.chat("again")
        await app.next_event(published, "job_finished")
        async with asyncio.timeout(5):
            while await app.runs.get_active_run("s1") is not None:  # noqa: ASYNC110
                await asyncio.sleep(0.02)

    [resumed] = [event for event in parent.events if event.get("tool_use_id") == "toolu_more"]
    assert resumed["output"] == "Message delivered to running agent child_a"
    assert resumed["metadata"] == {"session_id": "child_a", "steered": True}
    # One turn took the prompt: its second request carries it, and its result has the second reply.
    steered = adapter.requests["child_a"][2][-1]
    assert steered["meta"].get("steer") is True
    assert steered["content"] == [{"type": "text", "text": "also this"}]
    [result] = [
        block
        for message in app.store.load_raw_messages_sync("s1")
        if message["role"] == "user"
        for block in message["content"]
        if block["type"] == "text" and job_id(block)
    ]
    assert result["text"] == "Agent finished: Again\n\nsecond"


async def test_a_stopped_background_agent_wakes_the_session_with_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _SessionAdapter(
        s1=[_background_agent("toolu_agent"), _priced_reply("started", 0.01), _priced_reply("saw it", 0.01)],
        child_a=[None],
    )
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as published:
        first = await app.chat("delegate")
        await app.wait(first)
        [job] = app.jobs.jobs
        listed = (await app.client.get("/api/sessions/s1")).json()["jobs"]

        stopped = await app.client.delete(f"/api/sessions/s1/jobs/{job.id}")
        await asyncio.wait_for(job.task, 5)
        events = [published.get_nowait() for _ in range(published.qsize())]
        wake = await app.runs.get_active_run("s1")
        assert wake is not None
        await app.wait(wake)

    assert stopped.status_code == 200, stopped.text
    [info] = listed
    assert (info["tool_use_id"], info["name"], info["label"], info["session_id"]) == (
        "toolu_agent",
        "agent",
        "Find things",
        "child_a",
    )
    # The parent's runs and jobs; the child's own run is announced under "s1/child_a".
    assert [
        (event["type"], event.get("run", {}).get("id", event.get("job", {}).get("tool_use_id")))
        for event in events
        if event["session_id"] == "s1"
    ] == [
        ("run_started", first.id),
        ("job_started", "toolu_agent"),
        ("run_finished", first.id),
        ("run_started", wake.id),
        ("job_finished", "toolu_agent"),
    ]
    assert wake.wake is True
    assert wake.status == "completed"
    wake_input = adapter.requests["s1"][2][-1]
    assert _job_calls(wake_input) == ["toolu_agent"]
    [block] = wake_input["content"]
    assert block["type"] == "text"
    assert block["meta"]["job"]["status"] == "cancelled"
    assert block["text"].startswith("Agent finished: Find things\n\nerror: cancelled by the user")


def test_delete_refuses_while_a_subagent_holds_its_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs
    _seed_session(store, "s1", str(tmp_path))
    children = SessionStore(data_dir=store.agents_dir("s1"))

    with TestClient(app) as client:
        with children.lock("child_a", "a subagent turn"):
            refused = client.delete("/api/sessions/s1")
            kept = store.session_exists("s1")
        deleted = client.delete("/api/sessions/s1")

    assert refused.status_code == 409
    assert refused.json()["detail"]["message"].startswith("session child_a is in use by a subagent turn")
    assert kept
    assert deleted.status_code == 200
    assert not store.session_dir("s1").exists()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/api/sessions/%2e%2e", None),
        ("GET", "/api/sessions/%2e%2e/logs/escape", None),
        ("GET", "/api/sessions/%2e%2e/agents/x", None),
        ("POST", "/api/sessions/%2e%2e/queue", {"message": "hello", "input_id": "item-1"}),
        ("POST", "/api/sessions/%2e%2e/compact", {}),
    ],
)
def test_session_routes_reject_parent_ids_that_could_leave_the_data_directory(
    method: str, path: str, body: dict[str, str] | None
) -> None:
    with TestClient(create_app(serve_web=False)) as client:
        response = client.request(method, path, json=body)

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["path", "session_id"]]


def test_chat_rejects_a_session_id_the_session_routes_would_refuse() -> None:
    with TestClient(create_app(serve_web=False)) as client:
        response = client.post("/api/chat", json={"message": "hi", "session_id": "release.1"})

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["body", "session_id"]]


async def test_chat_rejects_rewind_to_compact_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=tmp_path / "sessions")
    await store.create_session("chat-42", cwd=str(tmp_path))
    for message in (
        build_message("user", [text_block("hello")]),
        build_message("assistant", [text_block("hi")]),
        build_marker("summary", trigger="auto", provider="p", model="m", context_window=100, keep_from=1),
        build_message("user", [text_block("explain X")]),
    ):
        await store.append_message("chat-42", message)

    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs

    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
        # Visible list: [user, assistant, compact, user_X]. Rewinding to the
        # compact marker (index 2) is invalid — it is not a real user message.
        response = await client.post(
            "/api/chat",
            json={
                "session_id": "chat-42",
                "message": "retry",
                "rewind_to": 2,
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "cwd": str(tmp_path),
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "rewind_to must reference a real user message"


async def test_chat_rejects_rewind_for_new_session_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=tmp_path / "sessions")
    runs = RunManager()
    app = create_api_app()
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_run_manager] = lambda: runs

    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
        response = await client.post(
            "/api/chat",
            json={
                "session_id": "new-session",
                "message": "retry",
                "rewind_to": 0,
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "cwd": str(tmp_path),
            },
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "rewind_to requires an existing session"
    assert not store.session_dir("new-session").exists()
