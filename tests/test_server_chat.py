"""Tests for chat, compact, config, streaming, steer/queue, permission review, and server events API."""

from __future__ import annotations

import asyncio
import copy
import json
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast, override

import httpx2
import pytest
from conftest import image_bytes, pdf_bytes
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.types import Message

from mycode import ToolContext, ToolExecutionResult, tool
from mycode.compact import build_marker
from mycode.messages import ConversationMessage, ToolUseBlock, build_message, text_block, tool_use_block
from mycode.providers import get_provider_adapter, list_supported_providers
from mycode.providers.base import MessageDone, ProviderError, ProviderRequest, ProviderStreamEvent, TextDelta
from mycode_cli.attachments import MAX_PDF_PAGES
from mycode_cli.codemode import ToolModule, python_tools
from mycode_cli.config import resolve_mycode_home, resolve_sessions_dir
from mycode_cli.server.app import create_api_app
from mycode_cli.server.run_manager import RunManager
from mycode_cli.sessions import SessionStore
from mycode_cli.tools import DEFAULT_TOOLS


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


class _CaptureAdapter:
    """Records provider requests and answers with scripted replies (default ``ok``)."""

    def __init__(self, *replies: ConversationMessage) -> None:
        self._replies = list(replies)
        self.requests: list[ProviderRequest] = []

    @property
    def last_request(self) -> ProviderRequest:
        return self.requests[-1]

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        self.requests.append(request)
        reply = (
            copy.deepcopy(self._replies.pop(0))
            if self._replies
            else {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
        )
        yield MessageDone(reply)


def _parse_sse(text: str) -> tuple[list[dict[str, Any]], bool]:
    events: list[dict[str, Any]] = []
    done = False
    for line in text.splitlines():
        if line == "data: [DONE]":
            done = True
        elif line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events, done


def _seed_session(store: SessionStore, session_id: str, cwd: str) -> None:
    async def seed() -> None:
        await store.create_session(session_id, cwd=cwd)
        await store.append_message(session_id, {"role": "user", "content": [{"type": "text", "text": "hello"}]})
        await store.append_message(
            session_id,
            {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "meta": {"cost": {"total": 0.25}}},
        )

    asyncio.run(seed())


class _LiveSSEStream:
    """Reads an ASGI SSE response incrementally without client-side buffering."""

    def __init__(self, app: FastAPI, path: str, query_string: bytes = b"") -> None:
        self._app = app
        self._path = path
        self._query_string = query_string
        self._body: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._disconnect = asyncio.Event()
        self._buffer = ""
        self.headers: list[tuple[bytes, bytes]] = []
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _LiveSSEStream:
        requested = False

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await self._disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                self.headers.extend(message["headers"])
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    self._body.put_nowait(chunk)
                if not message.get("more_body", False):
                    self._body.put_nowait(None)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": self._path,
            "raw_path": self._path.encode("ascii"),
            "root_path": "",
            "query_string": self._query_string,
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "state": {},
        }
        self._task = asyncio.create_task(self._app(scope, receive, send))
        return self

    async def next_frame(self) -> str | None:
        async with asyncio.timeout(5):
            while "\n\n" not in self._buffer:
                chunk = await self._body.get()
                if chunk is None:
                    return None
                self._buffer += chunk.decode()
        frame, self._buffer = self._buffer.split("\n\n", 1)
        return frame

    async def next_event(self) -> dict[str, Any] | None:
        while (frame := await self.next_frame()) is not None:
            if frame == "data: [DONE]":
                return None
            if frame.startswith("data: "):
                return cast(dict[str, Any], json.loads(frame[6:]))
        return None

    async def wait_for_event(self, event_type: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        seen: list[dict[str, Any]] = []
        while (event := await self.next_event()) is not None:
            seen.append(event)
            if event["type"] == event_type:
                return event, seen
        raise AssertionError(f"{event_type!r} never emitted; saw {seen!r}")

    async def drain_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        while (event := await self.next_event()) is not None:
            events.append(event)
        return events

    async def __aexit__(self, *_: object) -> None:
        self._disconnect.set()
        if self._task is not None:
            await asyncio.wait_for(self._task, 5)


# Chat API


@pytest.mark.parametrize("history", ["new", "empty", "timeline-only", "existing", "rewind"])
def test_chat_preserves_history_replay_and_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=resolve_sessions_dir())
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
    payload: dict[str, object] = {
        "session_id": "s1",
        "cwd": str(tmp_path),
        "message": "follow-up",
        "provider": "anthropic",
        "model": "claude-sonnet-4-6",
    }
    if history == "rewind":
        payload["rewind_to"] = 0

    with TestClient(create_api_app()) as client:
        response = client.post("/api/chat", json=payload)
        assert response.status_code == 200, response.text
        run_id = response.json()["run"]["id"]
        stream = client.get(f"/api/runs/{run_id}/stream")

    events, done = _parse_sse(stream.text)
    assert done
    *replayed, sent = adapter.last_request.messages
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
        pytest.param(
            {"message": "hi", "session_id": "release.1"},
            ["body", "session_id"],
            "String should match pattern",
            id="invalid-session-id",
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
    store = SessionStore(data_dir=resolve_sessions_dir())

    with TestClient(create_api_app()) as client:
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
    skill_dir = tmp_path / ".mycode" / "skills" / "ui"
    skill_dir.mkdir(parents=True)
    skill_dir.joinpath("SKILL.md").write_text(
        "---\nname: ui\ndescription: Design interfaces.\n---\n\nReview the interface carefully.\n",
        encoding="utf-8",
    )
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    prompt = "Use /ui to polish this page"

    with TestClient(create_api_app()) as client:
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
        client.get(f"/api/runs/{run_id}/stream")
        session = client.get("/api/sessions/skill-session").json()

    _date_notice, skill_block, prompt_block = adapter.last_request.messages[0]["content"]
    assert skill_block["type"] == "text"
    assert prompt_block["type"] == "text"
    assert "Review the interface carefully." in skill_block["text"]
    assert "description: Design interfaces." not in skill_block["text"]
    assert prompt_block["text"] == prompt
    assert session["session"]["title"] == prompt


def test_chat_bounds_text_attachments_and_saves_large_uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    (tmp_path / "big.txt").write_text("".join(f"row {i}\n" for i in range(10_000)), encoding="utf-8")
    # One long line: smaller than the byte cap, but still not shown whole.
    upload = "{" + "x" * 5000 + "}"

    with TestClient(create_api_app()) as client:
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
        client.get(f"/api/runs/{response.json()['run']['id']}/stream")

    attachment_texts: list[str] = []
    for block in adapter.last_request.messages[0]["content"][2:]:
        assert block["type"] == "text"
        attachment_texts.append(block["text"])
    workspace_file, uploaded, small = attachment_texts
    assert f"of {tmp_path / 'big.txt'}. Use read with offset=2001 to continue." in workspace_file
    [saved] = (resolve_sessions_dir() / "s1" / "tool-output").iterdir()
    assert saved.read_text(encoding="utf-8") == upload
    assert str(saved) in uploaded
    assert small == '<file name="small.txt">\nhello\n</file>'


def test_chat_includes_media_within_the_limits_and_saves_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    image, long_pdf = image_bytes((4, 4)), pdf_bytes(MAX_PDF_PAGES + 1)
    (tmp_path / "blob.bin").write_bytes(b"\x00\xff")

    with TestClient(create_api_app()) as client:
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
        client.get(f"/api/runs/{response.json()['run']['id']}/stream")

    included, uploaded, workspace_file = adapter.last_request.messages[0]["content"][2:]
    assert included == {
        "type": "image",
        "data": b64encode(image).decode(),
        "mime_type": "image/png",
        "name": "shot.png",
    }
    [saved] = (resolve_sessions_dir() / "s1" / "tool-output").iterdir()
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
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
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

    with TestClient(create_api_app()) as client:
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
            client.get(f"/api/runs/{response.json()['run']['id']}/stream")
        else:
            assert "reasoning effort" in response.json()["detail"]

    if expected_status == 200:
        assert adapter.last_request.reasoning_effort == expected_effort
    else:
        assert adapter.requests == []


def test_chat_legacy_max_tokens_reaches_provider_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    monkeypatch.setenv("TEST_API_KEY", "test-key")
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

    with TestClient(create_api_app()) as client:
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
        client.get(f"/api/runs/{response.json()['run']['id']}/stream")

    assert adapter.last_request.legacy_max_tokens is True


@pytest.mark.parametrize(("project_config", "expected"), [(None, 0.8), ({"compact_threshold": False}, 0.0)])
def test_config_reports_effective_compact_threshold(
    tmp_path: Path, project_config: dict[str, object] | None, expected: float
) -> None:
    project = tmp_path / "project"
    (project / ".mycode").mkdir(parents=True)
    if project_config is not None:
        (project / ".mycode" / "config.json").write_text(json.dumps(project_config), encoding="utf-8")

    with TestClient(create_api_app()) as client:
        config = client.get("/api/config", params={"cwd": str(project)}).json()

    assert config["compact_threshold"] == expected


def test_chat_rejects_rewind_to_compact_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=resolve_sessions_dir())

    async def seed() -> None:
        await store.create_session("chat-42", cwd=str(tmp_path))
        for message in (
            build_message("user", [text_block("hello")]),
            build_message("assistant", [text_block("hi")]),
            build_marker("summary", trigger="auto", provider="p", model="m", context_window=100, keep_from=1),
            build_message("user", [text_block("explain X")]),
        ):
            await store.append_message("chat-42", message)

    asyncio.run(seed())

    with TestClient(create_api_app()) as client:
        # Visible list: [user, assistant, compact, user_X]. Rewinding to the
        # compact marker (index 2) is invalid — it is not a real user message.
        response = client.post(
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


def test_chat_rejects_rewind_for_new_session_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=resolve_sessions_dir())

    with TestClient(create_api_app()) as client:
        response = client.post(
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


# Compact API


def test_compact_request_matches_the_chat_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    monkeypatch.setenv("XAI_API_KEY", "test-key")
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
    adapter = _CaptureAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    settings = {"provider": "custom", "model": "grok-4.5", "reasoning_effort": "low"}

    with TestClient(create_api_app()) as client:
        first = client.post("/api/chat", json={"session_id": "s1", "cwd": str(tmp_path), "message": "hi", **settings})
        assert first.status_code == 200
        client.get(f"/api/runs/{first.json()['run']['id']}/stream")

        unsupported = client.post("/api/sessions/s1/compact", json={**settings, "reasoning_effort": "high"})
        assert unsupported.status_code == 400
        assert "reasoning effort" in unsupported.json()["detail"]

        compacted = client.post("/api/sessions/s1/compact", json=settings)
        assert compacted.status_code == 200
        client.get(f"/api/runs/{compacted.json()['run']['id']}/stream")

    # Same system prompt, tools (the agent tool included) and effort, so the
    # summary request reuses the chat request's cached prefix. The output
    # limit follows each request's context.
    chat_request, summary_request = adapter.requests
    assert any(tool_def["name"] == "agent" for tool_def in chat_request.tools)
    assert replace(summary_request, messages=[], max_tokens=0) == replace(chat_request, messages=[], max_tokens=0)


def test_compact_endpoint_persists_marker_without_synthetic_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    adapter = _CaptureAdapter(
        {"role": "assistant", "content": [{"type": "text", "text": "ok"}], "meta": {"cost": {"total": 0.1}}}
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    store = SessionStore(data_dir=resolve_sessions_dir())
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(create_api_app()) as client:
        missing = client.post("/api/sessions/missing/compact", json={})
        assert missing.status_code == 404
        assert missing.json()["detail"] == "session not found"

        before_updated_at = client.get("/api/sessions/s1").json()["session"]["updated_at"]

        response = client.post(
            "/api/sessions/s1/compact",
            json={"provider": "anthropic", "model": "claude-sonnet-4-6"},
        )
        assert response.status_code == 200
        run = response.json()["run"]
        assert run["kind"] == "compact"
        assert run["status"] == "running"

        events, done = _parse_sse(client.get(f"/api/runs/{run['id']}/stream").text)
        assert done
        assert [(event["type"], event["trigger"]) for event in events] == [("compact", "manual")]

        session = client.get("/api/sessions/s1").json()

        # Immediately repeating compact finds no new context.
        repeat = client.post("/api/sessions/s1/compact", json={})
        assert repeat.status_code == 400
        assert repeat.json()["detail"] == "nothing to compact"

    assert session["session"]["updated_at"] > before_updated_at
    assert session["session_cost"] == pytest.approx({"total": 0.35})
    assert [message["role"] for message in session["messages"]] == ["user", "assistant", "compact"]
    assert session["messages"][-1]["content"][0]["text"] == "ok"
    assert session["messages"][-1]["meta"]["trigger"] == "manual"
    assert session["active_run"] is None
    seeded = adapter.last_request.messages[0]["content"][0]
    assert seeded["type"] == "text"
    assert seeded["text"] == "hello"


def test_compact_endpoint_conflicts_and_cancel_write_no_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    class _HangingAdapter:
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            await asyncio.Event().wait()
            yield MessageDone({"role": "assistant", "content": []})

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _HangingAdapter())
    store = SessionStore(data_dir=resolve_sessions_dir())
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(create_api_app()) as client:
        response = client.post("/api/sessions/s1/compact", json={})
        assert response.status_code == 200
        run = response.json()["run"]

        # While compacting: reconnect sees the compact run without an optimistic
        # turn, and compact, chat, queue, and steer all conflict.
        session = client.get("/api/sessions/s1").json()
        assert session["active_run"]["kind"] == "compact"
        assert session["session_cost"] == {"total": 0.25}
        assert [message["role"] for message in session["messages"]] == ["user", "assistant"]

        conflict = client.post("/api/sessions/s1/compact", json={})
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["message"] == "session already has a running task"
        assert conflict.json()["detail"]["run"]["id"] == run["id"]

        chat_conflict = client.post("/api/chat", json={"session_id": "s1", "cwd": str(tmp_path), "message": "hi"})
        assert chat_conflict.status_code == 409
        assert chat_conflict.json()["detail"]["message"] == "session already has a running task"
        assert chat_conflict.json()["detail"]["run"]["id"] == run["id"]

        queue_conflict = client.post("/api/sessions/s1/queue", json={"message": "a", "input_id": "q1"})
        assert queue_conflict.status_code == 409
        assert queue_conflict.json()["detail"] == {"message": "session has no running chat to queue on"}

        steer_conflict = client.post(f"/api/runs/{run['id']}/steer", json={"message": "a", "input_id": "s1"})
        assert steer_conflict.status_code == 409
        assert steer_conflict.json()["detail"]["message"] == "run is not a chat"
        assert steer_conflict.json()["detail"]["run"]["id"] == run["id"]

        cancelled = client.post(f"/api/runs/{run['id']}/cancel")
        assert cancelled.status_code == 200
        cancelled_run = cancelled.json()["run"]
        assert cancelled_run["status"] == "cancelled"
        assert cancelled_run["kind"] == "compact"
        assert cancelled_run["error"] is None

        events, done = _parse_sse(client.get(f"/api/runs/{run['id']}/stream").text)
        assert done
        assert events == [{"seq": 1, "type": "cancelled"}]

        session = client.get("/api/sessions/s1").json()

    assert [message["role"] for message in session["messages"]] == ["user", "assistant"]


# Run stream contract


def test_run_stream_resumes_after_seq_omits_retries_and_404s_unknown_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    class _RetryOnceAdapter:
        def __init__(self) -> None:
            self.attempts = 0

        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            self.attempts += 1
            if self.attempts == 1:
                raise ProviderError("overloaded", reason="http_status", retryable=True, retry_after=0.001)
            yield TextDelta("reply:done")
            yield MessageDone({"role": "assistant", "content": [{"type": "text", "text": "reply:done"}]})

    adapter = _RetryOnceAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    with TestClient(create_api_app()) as client:
        missing = client.get("/api/runs/missing/stream")
        assert missing.status_code == 404
        assert missing.json()["detail"] == "run not found"

        chat = client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "done"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]

        full, full_done = _parse_sse(client.get(f"/api/runs/{run_id}/stream").text)
        after_first, after_first_done = _parse_sse(client.get(f"/api/runs/{run_id}/stream", params={"after": 1}).text)
        after_all, after_all_done = _parse_sse(
            client.get(f"/api/runs/{run_id}/stream", params={"after": full[-1]["seq"]}).text
        )

    assert adapter.attempts == 2
    assert full_done
    assert after_first_done
    assert after_all_done
    assert all(event["type"] != "retry" for event in full)
    assert full[0] == {"seq": 1, "type": "text", "delta": "reply:done"}
    assert [event["type"] for event in full] == ["text", "usage"]
    assert after_first == full[1:]
    assert after_all == []


# Reconnect snapshots


async def test_session_snapshot_replays_pending_events_in_their_live_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "yolo"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    holding = asyncio.Event()
    release = asyncio.Event()

    @tool
    def look(path: str) -> ToolExecutionResult:
        """Return an image."""
        return ToolExecutionResult(
            output=f"looked at {path}",
            content=[{"type": "image", "data": "aGk=", "mime_type": "image/png"}],
        )

    @tool
    async def hold() -> str:
        """Pause before the tool results commit."""
        holding.set()
        await release.wait()
        return "held"

    monkeypatch.setattr("mycode_cli.runtime.DEFAULT_TOOLS", (*DEFAULT_TOOLS, look, hold))
    look_call: ToolUseBlock = {
        "type": "tool_use",
        "id": "call-1",
        "name": "look",
        "input": {"path": "shot.png"},
        "meta": {"native": {"signature": "sig"}},
    }
    adapter = _CaptureAdapter(
        build_message(
            "assistant",
            [look_call, tool_use_block(tool_id="call-2", name="hold", input={})],
            meta={"stop_reason": "tool_use"},
        ),
        build_message("assistant", [text_block("done")]),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={
                "session_id": "s1",
                "cwd": str(tmp_path),
                "provider": "anthropic",
                "model": "claude-sonnet-4-6",
                "message": "look",
            },
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]
        await asyncio.wait_for(holding.wait(), 2)
        session = (await client.get("/api/sessions/s1")).json()
        release.set()
        live, done = _parse_sse((await client.get(f"/api/runs/{run_id}/stream")).text)

    pending = session["pending_events"]
    assert pending == [
        {
            "seq": 1,
            "type": "usage",
            "context_window": 1_000_000,
            "model": "claude-sonnet-4-6",
            "turn_usage": {},
            "turn_duration_ms": pending[0]["turn_duration_ms"],
        },
        {"seq": 2, "type": "tool_start", "tool_call": {"id": "call-1", "name": "look", "input": {"path": "shot.png"}}},
        {"seq": 3, "type": "tool_done", "tool_use_id": "call-1", "output": "looked at shot.png", "is_error": False},
        {"seq": 4, "type": "tool_start", "tool_call": {"id": "call-2", "name": "hold", "input": {}}},
    ]
    assert done
    assert live[: len(pending)] == pending


async def test_session_snapshot_drops_live_output_only_of_the_finished_nested_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "yolo"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    # Each tool waits until the stream shows its last output, so no two outputs merge.
    shown = {"printed\n": asyncio.Event(), "chunk1\n": asyncio.Event(), "chunk2\n": asyncio.Event()}
    holding = asyncio.Event()
    release = asyncio.Event()

    @tool(streams_output=True)
    async def inner(ctx: ToolContext[Any]) -> str:
        """Emit two live output chunks before completing."""
        assert ctx.emit is not None
        ctx.emit("chunk1\n")
        await shown["chunk1\n"].wait()
        ctx.emit("chunk2\n")
        await shown["chunk2\n"].wait()
        return "nested"

    @tool(streams_output=True)
    async def outer(ctx: ToolContext[Any]) -> str:
        """Emit output, call inner, then pause."""
        assert ctx.emit is not None
        ctx.emit("printed\n")
        await shown["printed\n"].wait()
        await ctx.acall(inner, {})
        holding.set()
        await release.wait()
        return "done"

    monkeypatch.setattr("mycode_cli.runtime.DEFAULT_TOOLS", (*DEFAULT_TOOLS, outer, inner))
    adapter = _CaptureAdapter(
        build_message(
            "assistant", [tool_use_block(tool_id="p1", name="outer", input={})], meta={"stop_reason": "tool_use"}
        ),
        build_message("assistant", [text_block("ok")]),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "run"},
        )
        assert chat.status_code == 200, chat.text
        async with _LiveSSEStream(app, f"/api/runs/{chat.json()['run']['id']}/stream") as stream:
            for output, event in shown.items():
                shown_output, _ = await stream.wait_for_event("tool_output")
                assert shown_output["output"] == output
                event.set()
            await asyncio.wait_for(holding.wait(), 2)
            session = (await client.get("/api/sessions/s1")).json()
            release.set()
            await stream.drain_events()

    # The outputs of p1/1 at seq 5 and 6 went with its tool_done (seq 7);
    # the outer tool's own live output at seq 3 stays buffered.
    assert session["pending_events"][1:] == [
        {"seq": 2, "type": "tool_start", "tool_call": {"id": "p1", "name": "outer", "input": {}}},
        {"seq": 3, "type": "tool_output", "tool_use_id": "p1", "output": "printed\n"},
        {
            "seq": 4,
            "type": "tool_start",
            "tool_call": {"id": "p1/1", "name": "inner", "input": {}},
            "parent_tool_use_id": "p1",
        },
        {
            "seq": 7,
            "type": "tool_done",
            "tool_use_id": "p1/1",
            "output": "nested",
            "is_error": False,
            "parent_tool_use_id": "p1",
        },
    ]


async def test_session_snapshot_reports_evicted_output_as_a_seq_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_TOOL_OUTPUT_BUFFER_BYTES", 10)
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "yolo"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    first_shown = asyncio.Event()
    holding = asyncio.Event()
    release = asyncio.Event()

    @tool(streams_output=True)
    async def emit_twice(ctx: ToolContext[Any]) -> str:
        """Emit two 8-byte chunks exceeding the 10-byte cap."""
        assert ctx.emit is not None
        ctx.emit("a" * 8)
        await first_shown.wait()
        ctx.emit("b" * 8)
        holding.set()
        await release.wait()
        return "final"

    monkeypatch.setattr("mycode_cli.runtime.DEFAULT_TOOLS", (*DEFAULT_TOOLS, emit_twice))
    adapter = _CaptureAdapter(
        build_message(
            "assistant",
            [tool_use_block(tool_id="call-1", name="emit_twice", input={})],
            meta={"stop_reason": "tool_use"},
        ),
        build_message("assistant", [text_block("ok")]),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "run"},
        )
        assert chat.status_code == 200, chat.text
        async with _LiveSSEStream(app, f"/api/runs/{chat.json()['run']['id']}/stream") as stream:
            first, _ = await stream.wait_for_event("tool_output")
            assert first["output"] == "a" * 8
            first_shown.set()
            second, _ = await stream.wait_for_event("tool_output")
            assert second["output"] == "b" * 8
            await asyncio.wait_for(holding.wait(), 2)
            session = (await client.get("/api/sessions/s1")).json()
            release.set()
            await stream.drain_events()

    assert session["pending_events"] == [{"seq": 4, "type": "tool_output", "tool_use_id": "call-1", "output": "b" * 8}]


async def test_session_snapshot_history_ends_at_the_last_committed_user_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_EVENT_BUFFER_SIZE", 2)
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "yolo"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    store = SessionStore(data_dir=resolve_sessions_dir())
    await store.create_session("s1", cwd=str(tmp_path))
    await store.append_message("s1", build_message("user", [text_block("earlier")]))
    await store.append_message("s1", build_message("assistant", [text_block("answer")]))
    paused = asyncio.Event()
    resume = asyncio.Event()

    @tool
    def step() -> str:
        """Simple tool."""
        return "ok"

    class _PausingAdapter:
        """Step 1 calls ``step``; steps 2 and 3 stream one delta, then pause."""

        def __init__(self) -> None:
            self.steps = 0

        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            self.steps += 1
            if self.steps == 1:
                yield TextDelta("a")
                yield MessageDone(
                    build_message(
                        "assistant",
                        [text_block("a"), tool_use_block(tool_id="call-1", name="step", input={})],
                        meta={"stop_reason": "tool_use"},
                    )
                )
                return
            text = "b" if self.steps == 2 else "c"
            yield TextDelta(text)
            paused.set()
            await resume.wait()
            resume.clear()
            yield MessageDone(build_message("assistant", [text_block(text)]))

    monkeypatch.setattr("mycode_cli.runtime.DEFAULT_TOOLS", (*DEFAULT_TOOLS, step))
    adapter = _PausingAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "run"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]

        await asyncio.wait_for(paused.wait(), 2)
        paused.clear()
        during_step = (await client.get("/api/sessions/s1")).json()
        steer = await client.post(f"/api/runs/{run_id}/steer", json={"message": "now", "input_id": "s1"})
        assert steer.status_code == 200, steer.text
        resume.set()

        await asyncio.wait_for(paused.wait(), 2)
        after_steer = (await client.get("/api/sessions/s1")).json()
        resume.set()
        _, done = _parse_sse((await client.get(f"/api/runs/{run_id}/stream")).text)

    # Step 1 events were evicted (buffer size 2); history covers them through
    # the tool result, and only the current step's events replay onto it.
    messages = during_step["messages"]
    assert [message["role"] for message in messages] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[2]["content"][-1] == text_block("run")
    assert messages[3]["content"] == [text_block("a"), tool_use_block(tool_id="call-1", name="step", input={})]
    assert messages[4]["content"] == [
        {"type": "tool_result", "tool_use_id": "call-1", "output": "ok", "is_error": False}
    ]
    assert during_step["pending_events"] == [{"seq": 5, "type": "text", "delta": "b"}]

    # The steer enters history with its user_message event, so reconnects replay from there.
    steered = after_steer["messages"][-1]
    assert (steered["role"], steered["content"]) == ("user", [text_block("now")])
    assert (steered["meta"]["steer"], steered["meta"]["input_ids"]) == (True, ["s1"])
    assert after_steer["pending_events"] == [{"seq": 9, "type": "text", "delta": "c"}]
    assert done


# Steers and queue


@dataclass
class _GatedRun:
    """A chat run whose first provider request waits until finish()."""

    client: httpx2.AsyncClient
    store: SessionStore
    run_id: str
    release: asyncio.Event
    provider_inputs: list[ConversationMessage]

    async def finish(self) -> list[dict[str, Any]]:
        self.release.set()
        async with asyncio.timeout(5):
            response = await self.client.get(f"/api/runs/{self.run_id}/stream")
        assert response.status_code == 200
        events, done = _parse_sse(response.text)
        assert done
        return events


@asynccontextmanager
async def _gated_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[_GatedRun]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    started = asyncio.Event()
    release = asyncio.Event()
    provider_inputs: list[ConversationMessage] = []

    class _GatedAdapter(_CaptureAdapter):
        @override
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            provider_inputs.append(request.messages[-1])
            if not started.is_set():
                started.set()
                await release.wait()
            async for event in super().stream_turn(request):
                yield event

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _GatedAdapter())
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        response = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "first"},
        )
        assert response.status_code == 200, response.text
        await asyncio.wait_for(started.wait(), 2)
        yield _GatedRun(
            client=client,
            store=cast(SessionStore, app.state.store),
            run_id=response.json()["run"]["id"],
            release=release,
            provider_inputs=provider_inputs,
        )


async def test_steer_and_queue_endpoints_reject_bad_input_and_finished_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        missing = await client.post("/api/runs/missing/steer", json={"message": "x", "input_id": "s1"})
        assert missing.status_code == 404
        assert missing.json()["detail"] == "run not found"

        missing_file = {"type": "image", "path": "missing.png", "is_attachment": True}
        rejected_steer = await client.post(
            f"/api/runs/{run.run_id}/steer", json={"input": [missing_file], "input_id": "s2"}
        )
        assert rejected_steer.status_code == 400
        assert rejected_steer.json()["detail"] == "file not found: missing.png"

        rejected_queue = await client.post("/api/sessions/s1/queue", json={"input": [missing_file], "input_id": "q1"})
        assert rejected_queue.status_code == 400
        assert rejected_queue.json()["detail"] == "file not found: missing.png"

        await run.finish()
        late = await client.post(f"/api/runs/{run.run_id}/steer", json={"message": "late", "input_id": "s3"})
        assert late.status_code == 409
        assert late.json()["detail"]["message"] == "run is not accepting steers"
        assert late.json()["detail"]["run"]["status"] == "completed"

        idle = await client.post("/api/sessions/s1/queue", json={"message": "x", "input_id": "q2"})
        assert idle.status_code == 409
        assert idle.json()["detail"] == {"message": "session has no running chat to queue on"}


async def test_refused_steer_leaves_no_saved_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        await run.finish()
        upload = {"type": "text", "text": "row\n" * 10_000, "name": "rows.txt", "is_attachment": True}
        late = await run.client.post(f"/api/runs/{run.run_id}/steer", json={"input": [upload], "input_id": "s1"})

        assert late.status_code == 409
        assert late.json()["detail"]["message"] == "run is not accepting steers"
        assert not any((run.store.data_dir / "s1" / "tool-output").glob("upload-*"))


async def test_refused_queue_leaves_no_saved_upload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        upload_dir = run.store.data_dir / "s1" / "tool-output"
        saw_upload = False

        async def _refuse_enqueue(_self: RunManager, _state: Any, _message: ConversationMessage) -> bool:
            nonlocal saw_upload
            saw_upload = any(upload_dir.glob("upload-*"))
            return False

        monkeypatch.setattr(RunManager, "enqueue", _refuse_enqueue)
        upload = {"type": "text", "text": "row\n" * 10_000, "name": "rows.txt", "is_attachment": True}
        refused = await run.client.post("/api/sessions/s1/queue", json={"input": [upload], "input_id": "q1"})

        assert saw_upload
        assert refused.status_code == 409
        assert refused.json()["detail"] == {"message": "session has no running chat to queue on"}
        assert not any(upload_dir.glob("upload-*"))
        await run.finish()


async def test_queue_endpoints_return_404_for_input_no_longer_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        for input_id in ("q1", "q2"):
            queued = await client.post("/api/sessions/s1/queue", json={"message": input_id, "input_id": input_id})
            assert queued.status_code == 200, queued.text

        assert (await client.delete("/api/sessions/s1/queue/q1")).status_code == 200
        repeat_delete = await client.delete("/api/sessions/s1/queue/q1")
        assert repeat_delete.status_code == 404
        assert repeat_delete.json()["detail"] == "queued message not found"

        assert (await client.post("/api/sessions/s1/queue/q2/steer")).status_code == 200
        repeat_steer = await client.post("/api/sessions/s1/queue/q2/steer")
        assert repeat_steer.status_code == 404
        assert repeat_steer.json()["detail"] == "queued message not found"
        await run.finish()


async def test_steer_queued_returns_409_and_keeps_item_queued_when_run_refuses_steers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        assert (
            await client.post("/api/sessions/s1/queue", json={"message": "q1", "input_id": "q1"})
        ).status_code == 200

        # Pause between turns while the agent is idle (refusing steers) and the run is still active.
        between_turns = asyncio.Event()
        release_between = asyncio.Event()
        original_record = run.store.record_user_turn
        recorded = 0

        async def paused_record(*args: Any, **kwargs: Any) -> Any:
            nonlocal recorded
            recorded += 1
            if recorded == 1:
                between_turns.set()
                await release_between.wait()
            return await original_record(*args, **kwargs)

        monkeypatch.setattr(run.store, "record_user_turn", paused_record)
        run.release.set()
        await asyncio.wait_for(between_turns.wait(), 2)

        try:
            queued_second = await client.post("/api/sessions/s1/queue", json={"message": "q2", "input_id": "q2"})
            assert queued_second.status_code == 200, queued_second.text

            refused = await client.post("/api/sessions/s1/queue/q2/steer")
            assert refused.status_code == 409
            assert refused.json()["detail"]["message"] == "run is not accepting steers"
            assert refused.json()["detail"]["run"]["id"] == run.run_id

            pending = (await client.get("/api/sessions/s1")).json()["pending"]
            assert [item["meta"]["input_id"] for item in pending["queue"]] == ["q1", "q2"]
        finally:
            release_between.set()

        events = await run.finish()

    delivered = [event["message"] for event in events if event["type"] == "user_message"]
    assert [(msg["meta"].get("steer"), msg["meta"]["input_ids"]) for msg in delivered] == [
        (None, ["q1"]),
        (None, ["q2"]),
    ]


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


async def test_session_lists_a_queued_message_until_its_turn_is_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    started = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]

    class _TwoGatedAdapter:
        """Each of the two turns waits for its release before streaming."""

        def __init__(self) -> None:
            self.turns = 0

        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            turn = self.turns
            self.turns += 1
            started[turn].set()
            await release[turn].wait()
            yield TextDelta(f"reply{turn + 1}")
            yield MessageDone(build_message("assistant", [text_block(f"reply{turn + 1}")]))

    adapter = _TwoGatedAdapter()
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "first"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]
        await asyncio.wait_for(started[0].wait(), 2)
        queued = await client.post("/api/sessions/s1/queue", json={"message": "a", "input_id": "q1"})
        assert queued.status_code == 200, queued.text
        release[0].set()

        # The queued turn has committed its message, but the provider has yielded no event yet.
        await asyncio.wait_for(started[1].wait(), 2)
        session = (await client.get("/api/sessions/s1")).json()
        removed = await client.delete("/api/sessions/s1/queue/q1")
        release[1].set()
        events, done = _parse_sse((await client.get(f"/api/runs/{run_id}/stream")).text)

    assert session["pending"]["queue"] == [{"role": "user", "content": [text_block("a")], "meta": {"input_id": "q1"}}]
    assert [event["type"] for event in session["pending_events"]] == ["text", "usage"]
    assert removed.status_code == 404
    assert done
    assert [event["type"] for event in events] == ["text", "usage", "user_message", "text", "usage"]


async def test_steers_and_queue_are_delivered_and_persisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _gated_run(tmp_path, monkeypatch) as run:
        client = run.client
        steer = await client.post(f"/api/runs/{run.run_id}/steer", json={"message": "use sqlite", "input_id": "s1"})
        assert steer.status_code == 200, steer.text
        assert steer.json()["run"]["id"] == run.run_id
        for input_id in ("q1", "q2", "q3", "q4"):
            queued = await client.post("/api/sessions/s1/queue", json={"message": input_id, "input_id": input_id})
            assert queued.status_code == 200, queued.text
            assert queued.json()["run"]["id"] == run.run_id
        moved = await client.post("/api/sessions/s1/queue/q2/steer")
        assert moved.status_code == 200, moved.text
        assert moved.json()["run"]["id"] == run.run_id
        removed = await client.delete("/api/sessions/s1/queue/q3")
        assert removed.status_code == 200, removed.text
        assert removed.json()["run"]["id"] == run.run_id

        pending = (await client.get("/api/sessions/s1")).json()["pending"]
        assert [(item["content"][-1]["text"], item["meta"]) for item in pending["steers"]] == [
            ("use sqlite", {"input_id": "s1"}),
            ("q2", {"input_id": "q2"}),
        ]
        assert [item["meta"] for item in pending["queue"]] == [{"input_id": "q1"}, {"input_id": "q4"}]
        events = await run.finish()
        finished = (await client.get("/api/sessions/s1")).json()

    delivered = [event["message"] for event in events if event["type"] == "user_message"]
    assert [(message["meta"].get("steer"), message["meta"]["input_ids"]) for message in delivered] == [
        (True, ["s1", "q2"]),
        (None, ["q1", "q4"]),
    ]
    assert [message["content"] for message in delivered] == [
        [text_block("use sqlite"), text_block("q2")],
        [text_block("q1"), text_block("q4")],
    ]
    assert [message["content"] for message in run.provider_inputs[1:]] == [message["content"] for message in delivered]
    persisted = [message for message in run.store.load_raw_messages_sync("s1") if message["role"] == "user"]
    assert [message["meta"].get("input_ids") for message in persisted] == [None, ["s1", "q2"], ["q1", "q4"]]
    assert persisted[1]["meta"]["steer"] is True
    assert finished["active_run"] is None


# Permission decisions and nested calls


async def test_permission_decision_allow_and_404_for_unknown_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "readonly", "mode": "ask"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    output_file = tmp_path / "allowed.txt"
    command = f"echo allowed > {output_file}"
    adapter = _CaptureAdapter(
        build_message(
            "assistant",
            [tool_use_block(tool_id="call-1", name="bash", input={"command": command})],
            meta={"stop_reason": "tool_use"},
        ),
        build_message("assistant", [text_block("done")]),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "write it"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]

        async with _LiveSSEStream(app, f"/api/runs/{run_id}/stream") as stream:
            request, seen = await stream.wait_for_event("permission_request")
            assert (request["tool_use_id"], request["tool_name"], request["preview"]) == ("call-1", "bash", command)

            unknown_req = await client.post(
                f"/api/runs/{run_id}/decide", json={"request_id": "missing-id", "decision": "allow"}
            )
            assert unknown_req.status_code == 404
            assert unknown_req.json()["detail"] == "permission request not found"

            unknown_run = await client.post(
                "/api/runs/missing-run/decide", json={"request_id": "any", "decision": "allow"}
            )
            assert unknown_run.status_code == 404
            assert unknown_run.json()["detail"] == "permission request not found"

            allowed = await client.post(
                f"/api/runs/{run_id}/decide", json={"request_id": request["request_id"], "decision": "allow"}
            )
            assert allowed.status_code == 200
            assert allowed.json() == {"status": "ok"}

            events = seen + await stream.drain_events()

    assert output_file.read_text(encoding="utf-8") == "allowed\n"
    resolved = next(event for event in events if event["type"] == "permission_resolved")
    assert (resolved["request_id"], resolved["decision"]) == (request["request_id"], "allow")
    done = next(event for event in events if event["type"] == "tool_done")
    assert done["tool_use_id"] == "call-1"
    assert done["is_error"] is False


@pytest.mark.parametrize(
    ("action", "expected_output"),
    [
        pytest.param("deny", "error: permission denied by user", id="deny"),
        pytest.param("cancel", "error: cancelled", id="cancel"),
    ],
)
async def test_permission_deny_and_cancel_block_tool_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str, expected_output: str
) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "readonly", "mode": "ask"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    marker = tmp_path / "executed.txt"
    adapter = _CaptureAdapter(
        build_message(
            "assistant",
            [tool_use_block(tool_id="call-1", name="bash", input={"command": f"echo ran > {marker}"})],
            meta={"stop_reason": "tool_use"},
        ),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "run it"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]

        async with _LiveSSEStream(app, f"/api/runs/{run_id}/stream") as stream:
            request, seen = await stream.wait_for_event("permission_request")
            if action == "deny":
                response = await client.post(
                    f"/api/runs/{run_id}/decide", json={"request_id": request["request_id"], "decision": "deny"}
                )
                assert response.status_code == 200
                assert response.json() == {"status": "ok"}
            else:
                response = await client.post(f"/api/runs/{run_id}/cancel")
                assert response.status_code == 200
                cancelled_run = response.json()["run"]
                assert cancelled_run["status"] == "cancelled"
                assert cancelled_run["error"] is None
            events = seen + await stream.drain_events()

        session = (await client.get("/api/sessions/s1")).json()

    assert not marker.exists()
    resolved = next(event for event in events if event["type"] == "permission_resolved")
    assert (resolved["request_id"], resolved["decision"]) == (request["request_id"], "deny")
    done = next(event for event in events if event["type"] == "tool_done")
    assert (done["tool_use_id"], done["output"], done["is_error"]) == ("call-1", expected_output, True)
    assert events[-1]["type"] == "cancelled"
    assert session["active_run"] is None


async def test_nested_call_events_and_permission_review_name_their_parent_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"permission": {"level": "readonly", "mode": "ask"}}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    @tool
    def probe() -> str:
        """Needs approval."""
        return "probed"

    monkeypatch.setattr(
        "mycode_cli.runtime.DEFAULT_TOOLS",
        (*DEFAULT_TOOLS, *python_tools([ToolModule("demo", "Demo tools", {"probe": probe})])),
    )
    adapter = _CaptureAdapter(
        build_message(
            "assistant",
            [
                tool_use_block(
                    tool_id="call-1",
                    name="python",
                    input={"description": "Probe it", "code": "from demo import probe\nawait probe()"},
                )
            ],
            meta={"stop_reason": "tool_use"},
        ),
        build_message("assistant", [text_block("done")]),
    )
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "hi"},
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]

        async with _LiveSSEStream(app, f"/api/runs/{run_id}/stream") as stream:
            request, seen = await stream.wait_for_event("permission_request")
            allowed = await client.post(
                f"/api/runs/{run_id}/decide", json={"request_id": request["request_id"], "decision": "allow"}
            )
            assert allowed.status_code == 200
            events = seen + await stream.drain_events()

    assert (request["tool_use_id"], request["tool_name"], request["script"]) == ("call-1/1", "probe", "Probe it")
    assert "agent" not in request
    tool_events = [
        (event["type"], event.get("tool_use_id") or event["tool_call"]["id"], event.get("parent_tool_use_id"))
        for event in events
        if event["type"].startswith("tool_")
    ]
    assert tool_events == [
        ("tool_start", "call-1", None),
        ("tool_start", "call-1/1", "call-1"),
        ("tool_done", "call-1/1", "call-1"),
        ("tool_done", "call-1", None),
    ]
    assert next(event for event in events if event["type"] == "tool_done")["output"] == "probed"


# Server events stream


async def test_events_stream_announces_run_start_and_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _CaptureAdapter())
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        _LiveSSEStream(app, "/api/events") as stream,
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        # The stream opens with a comment as soon as the subscription exists.
        assert await stream.next_frame() == ": connected"

        response = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "hi"},
        )
        assert response.status_code == 200, response.text
        run_id = response.json()["run"]["id"]

        first = await stream.next_event()
        second = await stream.next_event()
        assert first is not None
        assert second is not None
        events = [first, second]
        headers = list(stream.headers)

    assert (b"content-type", b"text/event-stream; charset=utf-8") in headers
    assert [(event["type"], event["session_id"]) for event in events] == [("run_started", "s1"), ("run_finished", "s1")]
    started, finished = (cast(dict[str, object], event["run"]) for event in events)
    assert (started["id"], started["status"], started["kind"]) == (run_id, "running", "chat")
    assert (finished["id"], finished["status"]) == (run_id, "completed")
    assert "seq" not in events[0]
