"""Tests for background jobs, wake runs, and subagent child runs over HTTP/SSE."""

from __future__ import annotations

import asyncio
import copy
import json
import shlex
import string
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from fastapi import FastAPI
from starlette.types import Message

from mycode.messages import ConversationMessage, MessageMeta, text_block
from mycode.providers import get_provider_adapter, list_supported_providers
from mycode.providers.base import MessageDone, ProviderError, ProviderRequest, ProviderStreamEvent
from mycode.session import SessionStore as TimelineStore
from mycode.usage import Usage
from mycode_cli.background import BackgroundJobs, job_id
from mycode_cli.config import resolve_mycode_home
from mycode_cli.server.app import create_api_app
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


def _call(
    tool_use_id: str,
    name: str,
    tool_input: dict[str, Any],
    cost: float,
    *,
    usage: Usage | None = None,
) -> ConversationMessage:
    meta: MessageMeta = {"stop_reason": "tool_use", "cost": {"total": cost}}
    if usage is not None:
        meta["usage"] = usage
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tool_use_id, "name": name, "input": tool_input}],
        "meta": meta,
    }


def _priced_reply(text: str, cost: float, *, usage: Usage | None = None) -> ConversationMessage:
    meta: MessageMeta = {"cost": {"total": cost}}
    if usage is not None:
        meta["usage"] = usage
    return {"role": "assistant", "content": [{"type": "text", "text": text}], "meta": meta}


def _delegate(cost: float = 0.01, *, usage: Usage | None = None) -> ConversationMessage:
    """A parent turn whose call ``toolu_agent`` starts a blocking subagent."""

    return _call("toolu_agent", "agent", {"description": "Find things", "prompt": "look around"}, cost, usage=usage)


def _background_agent(tool_use_id: str) -> ConversationMessage:
    """A parent turn whose call ``tool_use_id`` starts a background subagent."""

    return _call(
        tool_use_id, "agent", {"description": "Find things", "prompt": "look around", "background": True}, 0.01
    )


def _job_calls(message: ConversationMessage) -> list[str | None]:
    return [((block.get("meta") or {}).get("job") or {}).get("tool_use_id") for block in message.get("content") or []]


def _parse_sse(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    done = False
    for line in text.splitlines():
        if line == "data: [DONE]":
            done = True
        elif line.startswith("data: "):
            events.append(json.loads(line[6:]))
    assert done
    return events


class _ScriptedAdapter:
    """Answers each request with the next scripted reply (or raises an exception); ``hold`` pauses that index."""

    def __init__(self, *replies: ConversationMessage | Exception, hold: int | None = None) -> None:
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
        reply = self.replies[index]
        if isinstance(reply, Exception):
            raise reply
        yield MessageDone(copy.deepcopy(reply))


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
            await asyncio.Event().wait()
        else:
            yield MessageDone(copy.deepcopy(reply))


class _LiveSSEStream:
    """Reads an ASGI SSE response incrementally without client-side buffering."""

    def __init__(self, app: FastAPI, path: str) -> None:
        self._app = app
        self._path = path
        self._body: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._disconnect = asyncio.Event()
        self._buffer = ""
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
            if message["type"] == "http.response.body":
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
            "query_string": b"",
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
            "state": {},
        }
        self._task = asyncio.create_task(self._app(scope, receive, send))
        return self

    async def next_event(self) -> dict[str, Any] | None:
        while True:
            async with asyncio.timeout(5):
                while "\n\n" not in self._buffer:
                    chunk = await self._body.get()
                    if chunk is None:
                        return None
                    self._buffer += chunk.decode()
            frame, self._buffer = self._buffer.split("\n\n", 1)
            if frame == "data: [DONE]":
                return None
            if frame.startswith("data: "):
                return cast(dict[str, Any], json.loads(frame[6:]))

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


@dataclass
class _JobApp:
    app: FastAPI
    client: httpx2.AsyncClient
    runs: RunManager
    store: SessionStore
    cwd: Path
    last_chat: dict[str, Any] = field(default_factory=dict)

    @property
    def jobs(self) -> BackgroundJobs:
        return self.runs.jobs_for("s1")

    async def chat(self, message: str, **extra: object) -> str:
        payload = {"session_id": "s1", "cwd": str(self.cwd), "provider": "anthropic", "message": message, **extra}
        response = await self.client.post("/api/chat", json=payload)
        assert response.status_code == 200, response.text
        self.last_chat = response.json()
        return str(self.last_chat["run"]["id"])

    async def stream_run(self, run_id: str) -> list[dict[str, Any]]:
        async with asyncio.timeout(5):
            response = await self.client.get(f"/api/runs/{run_id}/stream")
        assert response.status_code == 200, response.text
        return _parse_sse(response.text)

    async def next_event(
        self,
        events: asyncio.Queue[dict[str, Any]],
        event_type: str,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Collect events until one matches ``event_type`` (and optional filters)."""

        collected: list[dict[str, Any]] = []
        while True:
            event = await asyncio.wait_for(events.get(), 5)
            collected.append(event)
            if event["type"] != event_type:
                continue
            if run_id is not None and event.get("run", {}).get("id") != run_id:
                continue
            if session_id is not None and event.get("session_id") != session_id:
                continue
            return event, collected


@asynccontextmanager
async def _job_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, adapter: object, *, permission: str = "yolo"
) -> AsyncGenerator[_JobApp]:
    home = resolve_mycode_home()
    home.mkdir(parents=True)
    # Background commands here are compound shell commands.
    (home / "config.json").write_text(json.dumps({"permission": permission}), encoding="utf-8")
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
        yield _JobApp(app, client, cast(RunManager, app.state.runs), cast(SessionStore, app.state.store), tmp_path)


# Background jobs and wakes


async def test_result_after_the_turn_wakes_the_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("saw it"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build in the background")
        await app.stream_run(first_id)
        [info] = (await app.client.get("/api/sessions/s1")).json()["jobs"]
        assert (info["tool_use_id"], info["name"]) == ("toolu_bg", "bash")
        assert isinstance(info["pid"], int)
        assert datetime.fromisoformat(info["started_at"]).tzinfo is not None

        gate.touch()
        _, published = await app.next_event(events, "job_finished")
        # A job ends once its result is handed over, so the wake it triggers is announced first.
        wake_id = published[-2]["run"]["id"]
        assert [
            (event["type"], event.get("run", {}).get("id", event.get("job", {}).get("tool_use_id")))
            for event in published
        ] == [
            ("run_started", first_id),
            ("job_started", "toolu_bg"),
            ("run_finished", first_id),
            ("run_started", wake_id),
            ("job_finished", "toolu_bg"),
        ]
        assert published[1] == {"type": "job_started", "session_id": "s1", "job": info}
        assert published[4] == {"type": "job_finished", "session_id": "s1", "job": info}

        await app.stream_run(wake_id)
        wake_finished, _ = await app.next_event(events, "run_finished", run_id=wake_id)
        session = (await app.client.get("/api/sessions/s1")).json()

    assert wake_finished["run"]["status"] == "completed"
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
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        run_id = await app.chat("build in the background")
        await asyncio.wait_for(adapter.held.wait(), 5)
        gate.touch()
        await app.next_event(events, "job_finished")
        pending = (await app.client.get("/api/sessions/s1")).json()["pending"]
        adapter.release.set()
        await app.stream_run(run_id)
        session = (await app.client.get("/api/sessions/s1")).json()

    # Not restorable user input while it waits for the step boundary.
    assert pending == {"steers": [], "queue": []}
    assert session["active_run"] is None
    assert session["jobs"] == []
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
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build in the background")
        await asyncio.wait_for(adapter.held.wait(), 5)
        cancelled = await app.client.post(f"/api/runs/{first_id}/cancel")
        assert cancelled.json()["run"]["status"] == "cancelled"
        await app.next_event(events, "run_finished", run_id=first_id)

        gate.touch()
        _, after_cancel = await app.next_event(events, "job_finished")
        assert [event["type"] for event in after_cancel] == ["job_finished"]

        idle = (await app.client.get("/api/sessions/s1")).json()
        assert idle["active_run"] is None
        assert idle["jobs"] == []

        second_id = await app.chat("what happened?")
        await app.stream_run(second_id)

    # The client learns from the response that its message carried the result.
    assert _job_calls(app.last_chat["message"]) == ["toolu_bg", None]
    user_turn = app.store.load_raw_messages_sync("s1")[-2]
    assert user_turn["role"] == "user"
    assert _job_calls(user_turn) == ["toolu_bg", None]
    assert user_turn["content"][1] == text_block("what happened?")
    assert len(adapter.requests) == 3


async def test_a_wake_that_cannot_start_holds_the_result_for_the_next_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("seen"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build in the background")
        await app.stream_run(first_id)
        await app.next_event(events, "run_finished", run_id=first_id)

        with app.store.lock("s1", "other"):
            gate.touch()
            _, during_lock = await app.next_event(events, "job_finished")

        assert [event["type"] for event in during_lock] == ["job_finished"]
        assert (await app.client.get("/api/sessions/s1")).json()["active_run"] is None

        second_id = await app.chat("what happened?")
        await app.stream_run(second_id)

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
        first_id = await app.chat("build two things")
        await app.stream_run(first_id)
        await app.next_event(events, "run_finished", run_id=first_id)

        gate_a.touch()
        wake_a_started, _ = await app.next_event(events, "run_started", session_id="s1")
        wake_a_id = wake_a_started["run"]["id"]
        await asyncio.wait_for(adapter.held.wait(), 5)

        original_deliver = app.jobs.deliver
        assert original_deliver is not None
        b_arrived = asyncio.Event()

        async def observed_deliver() -> None:
            b_arrived.set()
            await original_deliver()

        app.jobs.deliver = observed_deliver

        # B finishes while wake A runs, but its delivery waits for the session lock.
        async with app.runs.session_operation("s1"):
            gate_b.touch()
            await asyncio.wait_for(b_arrived.wait(), 5)
            adapter.release.set()
            await app.next_event(events, "run_finished", run_id=wake_a_id)

        wake_b_started, _ = await app.next_event(events, "run_started", session_id="s1")
        wake_b_id = wake_b_started["run"]["id"]
        await app.stream_run(wake_b_id)
        session = (await app.client.get("/api/sessions/s1")).json()

    assert session["jobs"] == []
    assert session["active_run"] is None
    assert [_job_calls(request[-1]) for request in adapter.requests[3:]] == [["toolu_a"], ["toolu_b"]]


async def test_rewind_and_delete_kill_live_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "never"
    adapter = _ScriptedAdapter(
        _background_call("toolu_a", gate),
        _reply("started a"),
        _background_call("toolu_b", gate),
        _reply("started b"),
    )
    try:
        async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
            first_id = await app.chat("start a")
            await app.stream_run(first_id)
            assert [job["tool_use_id"] for job in (await app.client.get("/api/sessions/s1")).json()["jobs"]] == [
                "toolu_a"
            ]
            [job_a] = app.jobs.jobs

            second_id = await app.chat("start b instead", rewind_to=0)
            killed_a, _ = await app.next_event(events, "job_finished")
            assert killed_a["job"]["tool_use_id"] == "toolu_a"
            assert job_a.task.cancelled()
            assert _job_calls(app.last_chat["message"]) == [None]

            await app.stream_run(second_id)
            assert [job["tool_use_id"] for job in (await app.client.get("/api/sessions/s1")).json()["jobs"]] == [
                "toolu_b"
            ]
            [job_b] = app.jobs.jobs

            deleted = await app.client.delete("/api/sessions/s1")
            assert deleted.status_code == 200, deleted.text
            killed_b, _ = await app.next_event(events, "job_finished")
            assert killed_b["job"]["tool_use_id"] == "toolu_b"
            assert job_b.task.cancelled()
            after = (await app.client.get("/api/sessions/s1")).json()
            assert (after["session"], after["jobs"]) == (None, [])
    finally:
        gate.touch()


async def test_stopping_a_job_still_delivers_its_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tmp_path / "never"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("it was killed"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build in the background")
        await app.stream_run(first_id)
        await app.next_event(events, "run_finished", run_id=first_id)
        [info] = (await app.client.get("/api/sessions/s1")).json()["jobs"]

        stopped = await app.client.delete(f"/api/sessions/s1/jobs/{info['id']}")
        assert stopped.status_code == 200, stopped.text
        assert stopped.json() == {"status": "ok"}

        _, after_stop = await app.next_event(events, "job_finished")
        [wake_started] = [event for event in after_stop if event["type"] == "run_started"]
        wake_id = wake_started["run"]["id"]
        await app.stream_run(wake_id)
        wake_finished, _ = await app.next_event(events, "run_finished", run_id=wake_id)

        again = await app.client.delete(f"/api/sessions/s1/jobs/{info['id']}")
        unknown_job = await app.client.delete("/api/sessions/s1/jobs/job_missing")
        unknown_session = await app.client.delete(f"/api/sessions/nope/jobs/{info['id']}")

    assert wake_finished["run"]["status"] == "completed"
    [persisted] = [
        m for m in app.store.load_raw_messages_sync("s1") if m["role"] != "rewind" and _job_calls(m) == ["toolu_bg"]
    ]
    assert persisted["content"][0]["meta"]["job"]["exit_code"] < 0
    for response in (again, unknown_job, unknown_session):
        assert response.status_code == 404
        assert response.json()["detail"] == "background job not found"


async def test_result_arriving_while_a_request_holds_the_session_is_delivered_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = tmp_path / "gate"
    adapter = _ScriptedAdapter(_background_call("toolu_bg", gate), _reply("started"), _reply("saw both"))
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build in the background")
        await app.stream_run(first_id)
        await app.next_event(events, "run_finished", run_id=first_id)

        # Hold the next POST /api/chat inside session_operation right before take_pending().
        in_chat = asyncio.Event()
        release_chat = asyncio.Event()
        original_load_totals = app.store.load_totals
        paused_once = False

        async def paused_load_totals(session_id: str) -> Any:
            nonlocal paused_once
            if not paused_once:
                paused_once = True
                in_chat.set()
                await release_chat.wait()
            return await original_load_totals(session_id)

        original_deliver_pending = app.jobs.deliver_pending
        deliver_waiting = asyncio.Event()

        async def observed_deliver_pending() -> None:
            deliver_waiting.set()
            await original_deliver_pending()

        monkeypatch.setattr(app.store, "load_totals", paused_load_totals)
        monkeypatch.setattr(app.jobs, "deliver_pending", observed_deliver_pending)

        chat_task = asyncio.create_task(
            app.client.post(
                "/api/chat",
                json={"session_id": "s1", "cwd": str(tmp_path), "provider": "anthropic", "message": "follow up"},
            )
        )
        try:
            await asyncio.wait_for(in_chat.wait(), 5)
            gate.touch()
            await asyncio.wait_for(deliver_waiting.wait(), 5)
        finally:
            release_chat.set()

        response = await asyncio.wait_for(chat_task, 5)
        assert response.status_code == 200, response.text
        second_id = response.json()["run"]["id"]
        await app.stream_run(second_id)

        # Collect until both the chat run and the job have published completion.
        seen_second_end = False
        seen_job_end = False
        started_ids: list[str] = []
        while not (seen_second_end and seen_job_end):
            event = await asyncio.wait_for(events.get(), 5)
            if event["type"] == "run_started":
                started_ids.append(event["run"]["id"])
            elif event["type"] == "run_finished" and event["run"]["id"] == second_id:
                seen_second_end = True
            elif event["type"] == "job_finished":
                seen_job_end = True

        session = (await app.client.get("/api/sessions/s1")).json()

    assert _job_calls(response.json()["message"]) == ["toolu_bg", None]
    assert started_ids == [second_id]
    assert len(adapter.requests) == 3
    assert session["active_run"] is None
    assert [_job_calls(m) for m in session["messages"]].count(["toolu_bg", None]) == 1
    assert [_job_calls(m) for m in session["messages"]].count(["toolu_bg"]) == 0


@pytest.mark.parametrize("commit_fails", [True, False], ids=["pre-commit-disk-error", "post-commit-provider-error"])
async def test_wake_failure_suspends_only_when_its_message_never_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit_fails: bool
) -> None:
    gate_a, gate_b = tmp_path / "a", tmp_path / "b"
    replies: list[ConversationMessage | Exception] = [
        _background_call("toolu_a", gate_a),
        _background_call("toolu_b", gate_b),
        _reply("started"),
    ]
    if commit_fails:
        replies.append(_reply("saw both"))
    else:
        replies.extend([ProviderError("provider down"), _reply("saw b")])
    adapter = _ScriptedAdapter(*replies)

    append = TimelineStore.append_message

    async def failing_append(self: TimelineStore, session_id: str, message: ConversationMessage) -> None:
        if _job_calls(message) == ["toolu_a"]:
            raise OSError("disk full")
        await append(self, session_id, message)

    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as events:
        first_id = await app.chat("build two things")
        await app.stream_run(first_id)
        await app.next_event(events, "run_finished", run_id=first_id)

        if commit_fails:
            monkeypatch.setattr(TimelineStore, "append_message", failing_append)
        gate_a.touch()
        _, after_a = await app.next_event(events, "job_finished")
        [wake_a_started] = [event for event in after_a if event["type"] == "run_started"]
        wake_a_id = wake_a_started["run"]["id"]
        wake_a_finished, _ = await app.next_event(events, "run_finished", run_id=wake_a_id)
        assert wake_a_finished["run"]["status"] == "failed"

        if commit_fails:
            monkeypatch.setattr(TimelineStore, "append_message", append)
            gate_b.touch()
            _, after_b = await app.next_event(events, "job_finished")
            # Pre-commit wake failure suspended wakes and kept toolu_a pending alongside toolu_b.
            assert [event["type"] for event in after_b] == ["job_finished"]
            assert (await app.client.get("/api/sessions/s1")).json()["active_run"] is None

            second_id = await app.chat("what happened?")
            await app.stream_run(second_id)
            assert _job_calls(app.last_chat["message"]) == ["toolu_a", "toolu_b", None]
            assert len(adapter.requests) == 4
        else:
            gate_b.touch()
            _, after_b = await app.next_event(events, "job_finished")
            # Post-commit provider error left wakes enabled and did not re-deliver toolu_a.
            [wake_b_started] = [event for event in after_b if event["type"] == "run_started"]
            await app.stream_run(wake_b_started["run"]["id"])
            assert len(adapter.requests) == 5
            assert _job_calls(adapter.requests[3][-1]) == ["toolu_a"]
            assert _job_calls(adapter.requests[4][-1]) == ["toolu_b"]


# Subagent child runs


async def test_blocking_agent_runs_as_a_child_run_of_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _ScriptedAdapter(
        _delegate(0.01, usage={"input_tokens": 100, "output_tokens": 10}),
        # The child writes a file, which the parent's user must allow.
        _call(
            "toolu_write",
            "bash",
            {"command": f"echo hi > {tmp_path / 'out.txt'}"},
            0.02,
            usage={"input_tokens": 20, "output_tokens": 5},
        ),
        _priced_reply("found it", 0.03, usage={"input_tokens": 30, "output_tokens": 6}),
        _priced_reply("done", 0.1, usage={"input_tokens": 200, "output_tokens": 20}),
        hold=2,
    )
    async with (
        _job_app(tmp_path, monkeypatch, adapter, permission="safe") as app,
        app.runs.subscribe() as published,
    ):
        parent_id = await app.chat("delegate")
        async with _LiveSSEStream(app.app, f"/api/runs/{parent_id}/stream") as stream:
            request, seen = await stream.wait_for_event("permission_request")
            decided = await app.client.post(
                f"/api/runs/{parent_id}/decide", json={"request_id": request["request_id"], "decision": "allow"}
            )
            assert decided.status_code == 200, decided.text
            await asyncio.wait_for(adapter.held.wait(), 5)
            running = (await app.client.get("/api/sessions/s1/agents/child_a")).json()
            parent_running = (await app.client.get("/api/sessions/s1")).json()
            adapter.release.set()
            parent_events = seen + await stream.drain_events()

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
    assert running["session_usage"] == {"input_tokens": 20, "output_tokens": 5}
    assert running["session_cost"] == pytest.approx({"total": 0.02})
    assert running["jobs"] == []

    assert finished["active_run"] is None
    assert finished["session"]["last"]["status"] == "completed"
    assert [message["role"] for message in finished["messages"]] == ["user", "assistant", "user", "assistant"]
    assert finished["session_usage"] == {"input_tokens": 50, "output_tokens": 11}
    assert finished["session_cost"] == pytest.approx({"total": 0.05})
    assert finished["pending"] == {"steers": [], "queue": []}
    assert finished["jobs"] == []

    # The parent's live totals take the child's usage and cost from the agent result.
    [agent_done] = [event for event in parent_events if event["type"] == "tool_done"]
    assert agent_done["tool_use_id"] == "toolu_agent"
    assert agent_done["metadata"]["session_id"] == "child_a"
    assert agent_done["metadata"]["usage"] == {"input_tokens": 50, "output_tokens": 11}
    assert agent_done["metadata"]["cost"] == pytest.approx({"total": 0.05})
    final_usage = [event for event in parent_events if event["type"] == "usage"][-1]
    assert final_usage["session_usage"] == {"input_tokens": 350, "output_tokens": 41}
    assert final_usage["session_cost"] == pytest.approx({"total": 0.16})
    assert session["session_usage"] == {"input_tokens": 350, "output_tokens": 41}
    assert session["session_cost"] == pytest.approx({"total": 0.16})


async def test_stopping_the_parent_stops_its_blocking_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(_delegate(), _priced_reply("unused", 0.03), _priced_reply("unused", 0.1), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app, app.runs.subscribe() as published:
        parent_id = await app.chat("delegate")
        await asyncio.wait_for(adapter.held.wait(), 5)
        cancelled = await app.client.post(f"/api/runs/{parent_id}/cancel")
        parent_events = await app.stream_run(parent_id)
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
    [agent_done] = [event for event in parent_events if event["type"] == "tool_done"]
    assert agent_done["tool_use_id"] == "toolu_agent"
    assert agent_done["is_error"] is True
    assert agent_done["output"].endswith(
        "error: cancelled by the user after 0 tool calls; the agent's transcript is kept, "
        'continue it with resume="child_a"'
    )


async def test_steering_a_subagent_run_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(_delegate(), _priced_reply("found it", 0.03), _priced_reply("done", 0.1), hold=1)
    async with _job_app(tmp_path, monkeypatch, adapter) as app:
        parent_id = await app.chat("delegate")
        await asyncio.wait_for(adapter.held.wait(), 5)
        child_run = (await app.client.get("/api/sessions/s1/agents/child_a")).json()["active_run"]
        assert child_run is not None
        refused = await app.client.post(f"/api/runs/{child_run['id']}/steer", json={"message": "x", "input_id": "s1"})
        adapter.release.set()
        await app.stream_run(parent_id)

    assert child_run["kind"] == "agent"
    assert refused.status_code == 409
    assert refused.json()["detail"]["message"] == "run is not a chat"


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
        first_id = await app.chat("delegate")
        await app.stream_run(first_id)
        await app.next_event(published, "run_finished", run_id=first_id)

        parent_id = await app.chat("again")
        active_s1_runs: set[str] = set()
        job_done = False
        while not (job_done and not active_s1_runs):
            event = await asyncio.wait_for(published.get(), 5)
            if event["session_id"] != "s1":
                continue
            if event["type"] == "run_started":
                active_s1_runs.add(event["run"]["id"])
            elif event["type"] == "run_finished":
                active_s1_runs.discard(event["run"]["id"])
            elif event["type"] == "job_finished":
                job_done = True

        parent_events = await app.stream_run(parent_id)

    [resumed] = [event for event in parent_events if event.get("tool_use_id") == "toolu_more"]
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
        first_id = await app.chat("delegate")
        await app.stream_run(first_id)
        listed = (await app.client.get("/api/sessions/s1")).json()["jobs"]
        [info] = listed

        stopped = await app.client.delete(f"/api/sessions/s1/jobs/{info['id']}")
        _, events = await app.next_event(published, "job_finished")
        s1_events = [event for event in events if event["session_id"] == "s1"]
        wake_id = s1_events[-2]["run"]["id"]
        await app.stream_run(wake_id)
        wake_finished, _ = await app.next_event(published, "run_finished", run_id=wake_id)

    assert stopped.status_code == 200, stopped.text
    assert (info["tool_use_id"], info["name"], info["label"], info["session_id"]) == (
        "toolu_agent",
        "agent",
        "Find things",
        "child_a",
    )
    # The parent's runs and jobs; the child's own run is announced under "s1/child_a".
    assert [
        (event["type"], event.get("run", {}).get("id", event.get("job", {}).get("tool_use_id"))) for event in s1_events
    ] == [
        ("run_started", first_id),
        ("job_started", "toolu_agent"),
        ("run_finished", first_id),
        ("run_started", wake_id),
        ("job_finished", "toolu_agent"),
    ]
    assert wake_finished["run"]["status"] == "completed"
    wake_input = adapter.requests["s1"][2][-1]
    assert _job_calls(wake_input) == ["toolu_agent"]
    [block] = wake_input["content"]
    assert block["type"] == "text"
    assert block["meta"]["job"]["status"] == "cancelled"
    assert block["text"].startswith("Agent finished: Find things\n\nerror: cancelled by the user")
