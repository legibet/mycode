"""Tests for FastAPI app setup, CORS, static serving, and session endpoints."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event as ThreadEvent
from typing import Any, cast

import httpx2
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient
from starlette.types import Message

from mycode.messages import ConversationMessage
from mycode.providers import get_provider_adapter, list_supported_providers
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent, TextDelta
from mycode_cli.background import BackgroundJob
from mycode_cli.config import resolve_sessions_dir
from mycode_cli.server.app import create_api_app, create_web_app
from mycode_cli.server.run_manager import RunManager
from mycode_cli.sessions import SessionStore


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


class _ReplyAdapter:
    """Answers provider requests with ``ok`` unless ``replies`` supplies scripted turns."""

    def __init__(self, *replies: ConversationMessage) -> None:
        self._replies = list(replies)

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        reply = (
            copy.deepcopy(self._replies.pop(0))
            if self._replies
            else {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}
        )
        yield MessageDone(reply)


def _seed_session(store: SessionStore, session_id: str, cwd: str) -> None:
    async def seed() -> None:
        await store.create_session(session_id, cwd=cwd)
        await store.append_message(session_id, {"role": "user", "content": [{"type": "text", "text": "hello"}]})
        await store.append_message(
            session_id,
            {"role": "assistant", "content": [{"type": "text", "text": "hi"}], "meta": {"cost": {"total": 0.25}}},
        )

    asyncio.run(seed())


def _asgi_scope(path: str, query_string: bytes = b"") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": query_string,
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        "state": {},
    }


# App serving, lifespan, and CORS


def test_app_lifespans_isolate_resources_and_persist_cancelled_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = ThreadEvent()

    class _PartialAdapter:
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            yield TextDelta("partial reply")
            started.set()
            await asyncio.Event().wait()

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _PartialAdapter())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    first_home = tmp_path / "first"
    second_home = tmp_path / "second"

    monkeypatch.setenv("MYCODE_HOME", str(first_home))
    with TestClient(create_api_app()) as first:
        response = first.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "hello"},
        )
        assert response.status_code == 200, response.text
        assert started.wait(2)

        monkeypatch.setenv("MYCODE_HOME", str(second_home))
        with TestClient(create_api_app()) as second:
            assert second.get("/api/sessions").json()["sessions"] == []
            first_sessions = first.get("/api/sessions").json()["sessions"]
            assert [(s["id"], s["is_running"]) for s in first_sessions] == [("s1", True)]

        assert first.get("/api/sessions/s1").json()["active_run"]["status"] == "running"

    last = SessionStore(data_dir=first_home / "sessions").load_raw_messages_sync("s1")[-1]
    assert last["role"] == "assistant"
    assert last["meta"]["stop_reason"] == "cancelled"
    assert last["content"] == [{"type": "text", "text": "partial reply"}]


@pytest.mark.parametrize(
    ("factory", "has_static", "expected_status"),
    [
        pytest.param(create_web_app, True, 200, id="web-with-static"),
        pytest.param(create_web_app, False, 404, id="web-without-static"),
        pytest.param(create_api_app, True, 404, id="api-ignores-static"),
    ],
)
def test_web_root_serves_packaged_assets_only_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[[], FastAPI],
    has_static: bool,
    expected_status: int,
) -> None:
    static_dir = tmp_path / "static" if has_static else tmp_path / "missing"
    if has_static:
        static_dir.mkdir()
        (static_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("mycode_cli.server.app.web_static_path", lambda: static_dir)

    with TestClient(factory()) as client:
        response = client.get("/")

    assert response.status_code == expected_status


@pytest.mark.parametrize(
    ("factory", "origin", "expected_allow_origin"),
    [
        pytest.param(create_web_app, "http://localhost:5173", None, id="web-disables-cors-for-vite"),
        pytest.param(create_web_app, "https://example.com", None, id="web-disables-cors-for-external"),
        pytest.param(create_api_app, "http://localhost:5173", "http://localhost:5173", id="api-allows-localhost-vite"),
        pytest.param(create_api_app, "http://127.0.0.1:5173", "http://127.0.0.1:5173", id="api-allows-loopback-vite"),
        pytest.param(create_api_app, "https://example.com", None, id="api-denies-external"),
    ],
)
def test_cors_policy(
    factory: Callable[[], FastAPI],
    origin: str,
    expected_allow_origin: str | None,
) -> None:
    with TestClient(factory()) as client:
        response = client.options(
            "/api/settings",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
        )

    assert response.headers.get("access-control-allow-origin") == expected_allow_origin


# Sessions API


def test_session_load_returns_persisted_costs_and_handles_missing_session(tmp_path: Path) -> None:
    store = SessionStore(data_dir=resolve_sessions_dir())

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

    with TestClient(create_api_app()) as client:
        payload = client.get("/api/sessions/s1").json()
        missing = client.get("/api/sessions/missing").json()

    assert (missing["session"], missing["messages"], missing["jobs"]) == (None, [], [])
    assert (missing["session_usage"], missing["session_cost"], missing["active_run"]) == (None, None, None)

    user_message, priced, unpriced = payload["messages"]
    assert "cost" not in (user_message.get("meta") or {})
    assert priced["meta"]["cost"] == pytest.approx({"input": 0.01, "output": 0.01, "total": 0.02})
    assert "cost" not in unpriced["meta"]
    assert payload["session_usage"] == {"input_tokens": 20, "output_tokens": 10}
    assert payload["session_cost"] == pytest.approx({"total": 0.05})


async def test_running_session_uses_snapshot_cost_after_usage_eviction_then_loads_final_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_EVENT_BUFFER_SIZE", 1)
    (tmp_path / "note.txt").write_text("hi", encoding="utf-8")
    ready = asyncio.Event()
    release = asyncio.Event()

    class _EvictingUsageAdapter:
        def __init__(self) -> None:
            self.step = 0

        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            self.step += 1
            if self.step == 1:
                yield MessageDone(
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "call-1", "name": "read", "input": {"path": "note.txt"}}
                        ],
                        "meta": {"stop_reason": "tool_use", "cost": {"total": 0.5}},
                    }
                )
                return
            yield TextDelta("answer")
            ready.set()
            await release.wait()
            yield MessageDone({"role": "assistant", "content": [{"type": "text", "text": "answer"}]})

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _EvictingUsageAdapter())
    store = SessionStore(data_dir=resolve_sessions_dir())
    await store.create_session("s1", cwd=str(tmp_path))
    await store.append_message("s1", {"role": "assistant", "content": [], "meta": {"cost": {"total": 0.25}}})

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        started = await client.post(
            "/api/chat",
            json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "question"},
        )
        assert started.status_code == 200, started.text
        run_id = started.json()["run"]["id"]
        await asyncio.wait_for(ready.wait(), 2)

        active = (await client.get("/api/sessions/s1")).json()
        assert active["session_cost"] == pytest.approx({"total": 0.75})
        assert active["active_run"]["id"] == run_id
        assert [(event["type"], event["delta"]) for event in active["pending_events"]] == [("text", "answer")]

        release.set()
        stream = await client.get(f"/api/runs/{run_id}/stream")
        assert stream.status_code == 200
        assert "data: [DONE]" in stream.text

        finished = (await client.get("/api/sessions/s1")).json()
        assert finished["active_run"] is None
        assert finished["session_cost"] == pytest.approx({"total": 0.75})
        assert finished["messages"][-1]["content"][0]["text"] == "answer"


async def test_session_read_serializes_with_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_api_app()
    async with app.router.lifespan_context(app):
        store = cast(SessionStore, app.state.store)
        runs = cast(RunManager, app.state.runs)
        await store.create_session("s1", cwd=str(tmp_path))
        await store.append_message("s1", {"role": "user", "content": [{"type": "text", "text": "original"}]})

        reading = asyncio.Event()
        release_read = asyncio.Event()
        delete_waiting = asyncio.Event()
        delete_entered = asyncio.Event()
        original_load = store.load_session
        original_operation = runs.session_operation
        operation_calls = 0

        async def load(session_id: str) -> Any:
            reading.set()
            await release_read.wait()
            return await original_load(session_id)

        @asynccontextmanager
        async def observed_operation(session_id: str) -> AsyncGenerator[None]:
            nonlocal operation_calls
            operation_calls += 1
            is_delete = operation_calls == 2
            if is_delete:
                delete_waiting.set()
            async with original_operation(session_id):
                if is_delete:
                    delete_entered.set()
                yield

        monkeypatch.setattr(store, "load_session", load)
        monkeypatch.setattr(runs, "session_operation", observed_operation)

        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client:
            read = asyncio.create_task(client.get("/api/sessions/s1"))
            await asyncio.wait_for(reading.wait(), 2)
            deleting = asyncio.create_task(client.delete("/api/sessions/s1"))
            try:
                await asyncio.wait_for(delete_waiting.wait(), 2)
                await asyncio.sleep(0)
                assert not delete_entered.is_set()
            finally:
                release_read.set()
                before, changed = await asyncio.gather(read, deleting)
            assert before.json()["messages"][0]["content"][0]["text"] == "original"
            assert changed.status_code == 200
            after = (await client.get("/api/sessions/s1")).json()
            assert after["messages"] == []
            assert after["session_usage"] is None
            assert after["session_cost"] is None


async def test_session_search_endpoint_reports_running_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    started = asyncio.Event()
    release = asyncio.Event()

    class _GatedAdapter:
        async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
            del request
            started.set()
            await release.wait()
            yield MessageDone({"role": "assistant", "content": [{"type": "text", "text": "ok"}]})

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _GatedAdapter())
    store = SessionStore(data_dir=resolve_sessions_dir())
    await store.create_session("s_idle", cwd=str(tmp_path))
    await store.append_message(
        "s_idle", {"role": "user", "content": [{"type": "text", "text": "find the Idle Needle"}]}
    )

    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        chat = await client.post(
            "/api/chat",
            json={
                "session_id": "s_running",
                "cwd": str(tmp_path),
                "provider": "anthropic",
                "message": "find the Running Needle",
            },
        )
        assert chat.status_code == 200, chat.text
        run_id = chat.json()["run"]["id"]
        await asyncio.wait_for(started.wait(), 2)

        response = await client.get("/api/sessions/search", params={"q": "needle"})
        missing_q = await client.get("/api/sessions/search")

        release.set()
        await client.get(f"/api/runs/{run_id}/stream")

    assert missing_q.status_code == 422
    assert [error["loc"] for error in missing_q.json()["detail"]] == [["query", "q"]]

    by_id = {result["session"]["id"]: result for result in response.json()["results"]}
    assert set(by_id) == {"s_running", "s_idle"}
    assert by_id["s_running"]["session"]["is_running"] is True
    assert by_id["s_running"]["snippet"] == {"before": "find the Running ", "match": "Needle", "after": ""}
    assert by_id["s_idle"]["session"]["is_running"] is False
    assert by_id["s_idle"]["snippet"] == {"before": "find the Idle ", "match": "Needle", "after": ""}


def test_session_open_in_another_process_refuses_writes_until_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: _ReplyAdapter())
    store = SessionStore(data_dir=resolve_sessions_dir())
    _seed_session(store, "s1", str(tmp_path))

    with TestClient(create_api_app()) as client:
        with store.lock("s1", "the terminal UI"):
            refused = [
                client.post("/api/chat", json={"session_id": "s1", "cwd": str(tmp_path), "message": "hi"}),
                client.post("/api/sessions/s1/compact", json={}),
                client.delete("/api/sessions/s1"),
            ]
            # Reading needs no claim.
            session = client.get("/api/sessions/s1").json()

        for response in refused:
            assert response.status_code == 409
            assert response.json()["detail"]["message"].startswith("session s1 is in use by the terminal UI (pid ")
        assert [message["role"] for message in session["messages"]] == ["user", "assistant"]

        run = client.post("/api/chat", json={"session_id": "s1", "cwd": str(tmp_path), "message": "hi"}).json()["run"]
        with client.stream("GET", f"/api/runs/{run['id']}/stream") as stream:
            list(stream.iter_lines())

        # The finished run released its claim.
        with store.lock("s1", "the terminal UI"):
            pass


def test_delete_refuses_while_a_subagent_holds_its_lock(tmp_path: Path) -> None:
    store = SessionStore(data_dir=resolve_sessions_dir())
    _seed_session(store, "s1", str(tmp_path))
    children = SessionStore(data_dir=store.agents_dir("s1"))

    with TestClient(create_api_app()) as client:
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
    ("case", "child_id", "expected_status", "expected_detail", "expected_loc"),
    [
        pytest.param("missing", "child_missing", 404, "agent not found", None, id="missing"),
        pytest.param("starting", "child_starting", 404, "agent not found", None, id="dir-without-agent-json"),
        pytest.param("malformed", "child_edited", 404, "agent not found", None, id="malformed-agent-json"),
        pytest.param("invalid", "bad.id", 422, None, ["path", "child_id"], id="invalid-id"),
    ],
)
def test_agent_snapshot_rejects_missing_malformed_and_invalid_child(
    case: str,
    child_id: str,
    expected_status: int,
    expected_detail: str | None,
    expected_loc: list[str] | None,
) -> None:
    store = SessionStore(data_dir=resolve_sessions_dir())
    if case == "starting":
        # Created by the child lock before agent.json is written.
        (store.agents_dir("s1") / child_id).mkdir(parents=True)
    elif case == "malformed":
        # Hand-edited, without the fields its readers use.
        edited = store.agents_dir("s1") / child_id
        edited.mkdir(parents=True)
        (edited / "agent.json").write_text(
            json.dumps({"description": "d", "provider": "p", "model": "m"}), encoding="utf-8"
        )

    with TestClient(create_api_app()) as client:
        response = client.get(f"/api/sessions/s1/agents/{child_id}")

    assert response.status_code == expected_status
    if expected_detail is not None:
        assert response.json()["detail"] == expected_detail
    if expected_loc is not None:
        assert [error["loc"] for error in response.json()["detail"]] == [expected_loc]


async def test_log_route_streams_logs_and_follows_live_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mycode_cli.server.routers.sessions.LOG_POLL_SECONDS", 0.01)
    app = create_api_app()
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="http://test") as client,
    ):
        store = cast(SessionStore, app.state.store)
        runs = cast(RunManager, app.state.runs)
        logs = store.tool_output_dir("s1")
        logs.mkdir(parents=True)
        (logs / "bash-job_done.log").write_bytes(b"line 1\nline 2\n")

        whole = await client.get("/api/sessions/s1/logs/job_done")
        tail = await client.get("/api/sessions/s1/logs/job_done", params={"after": 7})
        missing = await client.get("/api/sessions/s1/logs/job_missing")
        invalid = await client.get("/api/sessions/s1/logs/bad.id")

        live = logs / "bash-job_live.log"
        live.write_bytes(b"first\n")
        exited = asyncio.Event()

        async def run() -> None:
            await exited.wait()

        runs.jobs_for("s1").add(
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

        # Drive ASGI directly so chunks arrive live without client-side full-body buffering.
        body: asyncio.Queue[bytes] = asyncio.Queue()
        done_body = asyncio.Event()
        requested = False

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await done_body.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    body.put_nowait(chunk)
                if not message.get("more_body", False):
                    done_body.set()

        stream = asyncio.create_task(app(_asgi_scope("/api/sessions/s1/logs/job_live"), receive, send))
        try:
            assert await asyncio.wait_for(body.get(), 2) == b"first\n"
            assert not stream.done()
            with live.open("ab") as log:
                log.write(b"second\n")
            assert await asyncio.wait_for(body.get(), 2) == b"second\n"
            assert not stream.done()
            exited.set()
            await asyncio.wait_for(stream, 2)
        finally:
            exited.set()
            done_body.set()
            if not stream.done():
                stream.cancel()

    assert (whole.status_code, whole.text) == (200, "line 1\nline 2\n")
    assert whole.headers["content-type"].startswith("text/plain")
    assert tail.text == "line 2\n"
    assert missing.status_code == 404
    assert missing.json()["detail"] == "log not found"
    assert invalid.status_code == 422
    assert [error["loc"] for error in invalid.json()["detail"]] == [["path", "job_id"]]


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
    with TestClient(create_api_app()) as client:
        response = client.request(method, path, json=body)

    assert response.status_code == 422
    assert [error["loc"] for error in response.json()["detail"]] == [["path", "session_id"]]
