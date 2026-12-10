"""Tests for in-process run management, concurrency invariants, and ServerAgentHost."""

from __future__ import annotations

import asyncio
import copy
import gc
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mycode import (
    Agent,
    CancelledEvent,
    Hooks,
    ToolExecutionResult,
    ToolHookContext,
    build_message,
    text_block,
    tool,
)
from mycode.messages import ConversationMessage, MessageMeta, TextBlock, tool_use_block, user_text_message
from mycode.models import resolve_model_metadata
from mycode.providers import get_provider_adapter, list_supported_providers
from mycode.providers.base import (
    MessageDone,
    ProviderError,
    ProviderRequest,
    ProviderStreamEvent,
    TextDelta,
)
from mycode.session import SessionStore as TimelineStore
from mycode.usage import Usage
from mycode_cli.background import BackgroundJob, BackgroundJobs
from mycode_cli.config import ResolvedProvider, Settings
from mycode_cli.server.run_manager import (
    FINISHED_RUN_TTL_SECONDS,
    ActiveRunError,
    RunManager,
    RunState,
    ServerAgentHost,
)
from mycode_cli.sessions import SessionStore, SessionTotals
from mycode_cli.workspace import ChildOutcome

pytestmark = pytest.mark.asyncio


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


class _Adapter:
    """Delegates ``stream_turn`` to a per-test async generator function."""

    def __init__(self, handler: Callable[[ProviderRequest], AsyncIterator[ProviderStreamEvent]]) -> None:
        self._handler = handler

    def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        return self._handler(request)


class _ScriptedAdapter:
    """Answers each request with the next scripted reply (or raises an exception); ``hold`` pauses that index."""

    def __init__(self, *replies: ConversationMessage | Exception, hold: int | None = None) -> None:
        self.replies = list(replies)
        self.requests: list[ProviderRequest] = []
        self.hold = hold
        self.held = asyncio.Event()
        self.release = asyncio.Event()

    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        index = len(self.requests)
        self.requests.append(request)
        if index == self.hold:
            self.held.set()
            await self.release.wait()
        reply = self.replies[index] if index < len(self.replies) else build_message("assistant", [text_block("reply")])
        if isinstance(reply, Exception):
            raise reply
        for block in reply["content"]:
            if block["type"] == "text" and block["text"]:
                yield TextDelta(block["text"])
        yield MessageDone(copy.deepcopy(reply))


def _agent(**kwargs: Any) -> Agent:
    defaults: dict[str, Any] = {
        "provider": "openai",
        "model": "test-model",
        "context_window": 1_000,
        "api_key": "k",
    }
    return Agent(**(defaults | kwargs))


def _use_adapter(monkeypatch: pytest.MonkeyPatch, adapter: object) -> None:
    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _provider: adapter)


async def _wait_for_run_task(manager: RunManager, run_id: str) -> RunState:
    state = await manager.get_run(run_id)
    assert state is not None
    assert state.task is not None
    await state.task
    return state


async def _wait_for_event(manager: RunManager, run_id: str, event_type: str) -> dict[str, Any]:
    async with asyncio.timeout(2):
        async for event in manager.stream_events(run_id, after=0):
            if event.get("type") == event_type:
                return event
    raise AssertionError(f"{event_type!r} never emitted")


def _totals(cost: float | None, usage: Usage | None = None) -> SessionTotals:
    return SessionTotals(usage=usage or {}, cost={"total": cost} if cost is not None else None)


def _input(text: str, input_id: str) -> ConversationMessage:
    return {"role": "user", "content": [{"type": "text", "text": text}], "meta": {"input_id": input_id}}


# Usage composition and SSE wire-shape invariants


@pytest.mark.parametrize(
    ("session_cost_base", "turn_cost", "expected"),
    [
        (0.40, 0.01, 0.41),
        (0.40, None, 0.40),
        (None, 0.01, 0.01),
        (None, None, None),
    ],
)
async def test_usage_events_compose_known_session_totals(
    monkeypatch: pytest.MonkeyPatch,
    session_cost_base: float | None,
    turn_cost: float | None,
    expected: float | None,
) -> None:
    meta: MessageMeta = {"usage": {"input_tokens": 100, "output_tokens": 10}}
    if turn_cost is not None:
        meta["cost"] = {"total": turn_cost}
    _use_adapter(monkeypatch, _ScriptedAdapter(build_message("assistant", [text_block("ok")], meta=meta)))
    manager = RunManager()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("hi"),
        base_messages=[],
        agent=_agent(),
        session_base=_totals(session_cost_base, usage={"input_tokens": 50}),
    )
    state = await _wait_for_run_task(manager, run["id"])

    [usage_event] = [event for event in state.events if event["type"] == "usage"]
    expected_cost = pytest.approx({"total": expected}) if expected is not None else None
    assert usage_event["session_usage"] == {"input_tokens": 150, "output_tokens": 10}
    assert usage_event.get("session_cost") == expected_cost
    assert state.session_totals.cost == expected_cost
    assert usage_event["model"] == "test-model"
    assert usage_event["context_window"] == 1_000


async def test_snapshot_lists_the_user_message_before_the_run_commits_it(monkeypatch: pytest.MonkeyPatch) -> None:
    # Over HTTP a request cannot be made to land deterministically before the
    # run task first runs, so this window is covered here.
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("run"),
        base_messages=[build_message("assistant", [text_block("Earlier")])],
        agent=_agent(),
    )

    # The run task has not started, so nothing is committed yet.
    snapshot = await manager.snapshot_session("session-1")

    assert snapshot is not None
    assert [(m["role"], m["content"]) for m in snapshot["messages"]] == [
        ("assistant", [text_block("Earlier")]),
        ("user", [text_block("run")]),
    ]
    assert snapshot["pending_events"] == []
    await _wait_for_run_task(manager, run["id"])


# Session locks


async def test_session_locks_are_reclaimed_after_normal_and_exceptional_exit() -> None:
    manager = RunManager()
    for index in range(100):
        async with manager.session_operation(str(index)):
            pass
    gc.collect()
    assert not manager._session_locks

    with pytest.raises(ValueError, match="operation failed"):
        async with manager.session_operation("failed"):
            raise ValueError("operation failed")
    gc.collect()
    assert not manager._session_locks


async def test_session_lock_preserves_waiters_across_cancellation_and_handoff() -> None:
    manager = RunManager()
    queued = {name: asyncio.Event() for name in ("cancelled", "waiting", "newcomer")}
    entered = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def operation(name: str) -> None:
        queued[name].set()
        async with manager.session_operation("shared"):
            order.append(name)
            entered.set()
            await release.wait()

    async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
        async with manager.session_operation("shared"):
            cancelled = tasks.create_task(operation("cancelled"))
            tasks.create_task(operation("waiting"))
            await queued["cancelled"].wait()
            await queued["waiting"].wait()
            assert order == []
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled

        # A new caller arrives before the queued waiter resumes.
        tasks.create_task(operation("newcomer"))
        await entered.wait()
        await queued["newcomer"].wait()
        assert order == ["waiting"]
        release.set()

    assert order == ["waiting", "newcomer"]


# Cancellation, cleanup, shutdown, and TTL pruning


async def test_cancel_only_marks_target_run_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    releases = {"session-1": asyncio.Event(), "session-2": asyncio.Event()}

    async def stream(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        assert request.session_id is not None
        first_block = request.messages[-1]["content"][0]
        assert first_block["type"] == "text"
        yield TextDelta(f"reply:{first_block['text']}")
        await releases[request.session_id].wait()
        yield MessageDone(build_message("assistant", [text_block("done")]))

    _use_adapter(monkeypatch, _Adapter(stream))
    manager = RunManager()
    first = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(session_id="session-1"),
    )
    second = await manager.start_run(
        cwd="/work",
        session_id="session-2",
        user_message=user_text_message("second"),
        base_messages=[],
        agent=_agent(session_id="session-2"),
    )

    collected: list[dict[str, object]] = []
    got_text = asyncio.Event()

    async def collect() -> None:
        async for event in manager.stream_events(first["id"], after=0):
            collected.append(event)
            if event["type"] == "text":
                got_text.set()

    follower = asyncio.create_task(collect())
    await asyncio.wait_for(got_text.wait(), 2)

    cancelled = await manager.cancel_run(first["id"])
    assert cancelled is not None
    assert cancelled["status"] == "cancelled"
    assert "error" not in cancelled
    assert not await manager.has_active_run("session-1")
    await follower

    assert collected[0]["type"] == "text"
    assert collected[-1] == {"seq": 2, "type": "cancelled"}

    updated_first = await manager.get_run(first["id"])
    updated_second = await manager.get_run(second["id"])
    assert updated_first is not None
    assert updated_first.status == "cancelled"
    assert updated_second is not None
    assert updated_second.status == "running"

    releases["session-2"].set()
    await _wait_for_run_task(manager, second["id"])


async def test_cancelled_error_in_agent_still_finalizes_run(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stream(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        yield TextDelta("partial")
        raise asyncio.CancelledError

    _use_adapter(monkeypatch, _Adapter(stream))
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(),
    )

    final = await _wait_for_run_task(manager, run["id"])
    assert final.status == "cancelled"
    assert final.error is None
    assert [event["type"] for event in final.events] == ["text", "cancelled"]
    # Active-session lock must be released so the next /api/chat does not 409.
    assert not await manager.has_active_run("session-1")


async def test_persist_failure_after_cancel_marks_run_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()

    async def stream(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        yield TextDelta("partial")
        started.set()
        await asyncio.Event().wait()

    original_append = TimelineStore.append_message

    async def fail_partial_persist(self: TimelineStore, session_id: str, message: ConversationMessage) -> None:
        if message["role"] == "assistant":
            raise OSError("disk full")
        await original_append(self, session_id, message)

    _use_adapter(monkeypatch, _Adapter(stream))
    monkeypatch.setattr(TimelineStore, "append_message", fail_partial_persist)
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("hi"),
        base_messages=[],
        agent=_agent(session_dir=tmp_path / "sessions", session_id="session-1"),
    )
    await asyncio.wait_for(started.wait(), 2)

    finished = await manager.cancel_run(run["id"])
    assert finished is not None
    assert finished["status"] == "failed"

    state = await manager.get_run(run["id"])
    assert state is not None
    assert state.status == "failed"
    assert state.events[-1] == {"seq": 2, "type": "error", "message": "disk full"}
    assert not any(event["type"] == "cancelled" for event in state.events)
    assert not await manager.has_active_run("session-1")


async def test_shutdown_preserves_tool_cleanup_after_cancel_request_is_interrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleaned_up = False

    @tool
    async def wait_tool() -> str:
        """Wait for cancellation and release resources."""
        nonlocal cleaned_up
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning_up.set()
            await release_cleanup.wait()
            cleaned_up = True
        return "cleaned up"

    _use_adapter(
        monkeypatch,
        _ScriptedAdapter(
            build_message(
                "assistant",
                [tool_use_block(tool_id="call-1", name="wait_tool", input={})],
                meta={"stop_reason": "tool_use"},
            )
        ),
    )
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(tools=[wait_tool]),
    )
    await asyncio.wait_for(started.wait(), 2)
    request = asyncio.create_task(manager.cancel_run(run["id"]))
    await asyncio.wait_for(cleaning_up.wait(), 2)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    state = await manager.get_run(run["id"])
    assert state is not None
    assert state.task is not None
    closing = asyncio.create_task(manager.aclose())
    try:
        await asyncio.sleep(0)
        assert not state.task.done()
    finally:
        release_cleanup.set()
        await asyncio.wait_for(closing, 2)
    assert cleaned_up
    assert state.status == "cancelled"
    assert state.error is None
    types = [event["type"] for event in state.events]
    assert types[-1] == "cancelled"
    done = next(event for event in state.events if event["type"] == "tool_done")
    assert done["is_error"] is True
    assert done["output"] == "cleaned up"
    assert "error" not in types


async def test_close_cancels_all_runs_and_waits_for_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleaned_up = False
    review_decision: str | None = None

    @tool
    async def wait_tool() -> str:
        """Hold cleanup until released."""
        nonlocal cleaned_up
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning_up.set()
            await release_cleanup.wait()
            cleaned_up = True
        return "cleaned up"

    @tool
    def guarded() -> str:
        """Guarded by a before_tool review hook."""
        return "unexpected"

    manager = RunManager()
    hooks = Hooks()

    @hooks.before_tool
    async def review_hook(ctx: ToolHookContext[Any]) -> ToolExecutionResult | None:
        nonlocal review_decision
        review_decision = await manager.request_decision(
            session_id="review",
            tool_call_id=ctx.tool_call_id,
            tool_name=ctx.tool_name,
            preview="ls",
        )
        return ToolExecutionResult(output="error: permission denied by user", is_error=True)

    async def stream(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        tool_name = "wait_tool" if request.session_id == "s1" else "guarded"
        yield MessageDone(
            build_message(
                "assistant",
                [tool_use_block(tool_id="call-1", name=tool_name, input={})],
                meta={"stop_reason": "tool_use"},
            )
        )

    _use_adapter(monkeypatch, _Adapter(stream))
    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(session_id="s1", tools=[wait_tool]),
    )
    review_run = await manager.start_run(
        cwd="/work",
        session_id="review",
        user_message=user_text_message("check"),
        base_messages=[],
        agent=_agent(session_id="review", tools=[guarded], hooks=hooks),
    )
    await asyncio.wait_for(started.wait(), 2)
    await _wait_for_event(manager, review_run["id"], "permission_request")

    closing = asyncio.create_task(manager.aclose())
    await asyncio.wait_for(cleaning_up.wait(), 2)
    try:
        resolved = await _wait_for_event(manager, review_run["id"], "permission_resolved")
        assert resolved["decision"] == "deny"
        assert review_decision == "deny"
        assert not closing.done()
    finally:
        release_cleanup.set()
        await asyncio.wait_for(closing, 2)

    assert cleaned_up
    assert await manager.get_run(run["id"]) is None
    assert not await manager.has_active_run("s1")


async def test_close_before_run_task_starts_skips_agent_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()

    async def stream(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        started.set()
        yield MessageDone(build_message("assistant", [text_block("ok")]))

    _use_adapter(monkeypatch, _Adapter(stream))
    manager = RunManager()
    await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(),
    )
    async with asyncio.timeout(2):
        await manager.aclose()
    assert not started.is_set()


async def test_finished_run_is_pruned_after_reconnect_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 100.0
    monkeypatch.setattr("mycode_cli.server.run_manager.time", SimpleNamespace(monotonic=lambda: now))
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("done"),
        base_messages=[],
        agent=_agent(),
    )
    await _wait_for_run_task(manager, run["id"])

    now = 100.0 + FINISHED_RUN_TTL_SECONDS - 1
    still_cached = await manager.get_run(run["id"])
    assert still_cached is not None
    assert still_cached.status == "completed"
    assert await manager.snapshot_session("session-1") is None

    now = 100.0 + FINISHED_RUN_TTL_SECONDS
    assert await manager.get_run(run["id"]) is None


# Compact runs


async def test_compact_run_failure_emits_error_and_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    completed: list[str] = []

    async def on_complete(session_id: str) -> None:
        completed.append(session_id)

    run = await manager.start_compact(
        cwd="/work",
        session_id="session-1",
        base_messages=[],
        agent=_agent(messages=[]),
        session_base=_totals(0.4),
        on_complete=on_complete,
    )
    state = await _wait_for_run_task(manager, run["id"])

    assert state.status == "failed"
    assert state.session_totals == _totals(0.4)
    assert state.error == "nothing to compact"
    assert state.events == [{"seq": 1, "type": "error", "message": "nothing to compact"}]
    assert completed == []
    assert not await manager.has_active_run("session-1")


async def test_chat_and_compact_conflict_on_same_session(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(build_message("assistant", [text_block("summary")]), hold=0)
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    history = [user_text_message("hello"), build_message("assistant", [text_block("hi")])]

    run = await manager.start_compact(
        cwd="/work",
        session_id="session-1",
        base_messages=history,
        agent=_agent(messages=history),
    )

    with pytest.raises(ActiveRunError):
        await manager.start_run(
            cwd="/work",
            session_id="session-1",
            user_message=user_text_message("hi"),
            base_messages=[],
            agent=_agent(),
        )
    with pytest.raises(ActiveRunError):
        await manager.start_compact(
            cwd="/work",
            session_id="session-1",
            base_messages=history,
            agent=_agent(messages=history),
        )

    await asyncio.wait_for(adapter.held.wait(), 2)
    adapter.release.set()
    await _wait_for_run_task(manager, run["id"])


# Steers and queue


async def test_sdk_user_message_advances_the_session_base(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(
        build_message(
            "assistant",
            [text_block("first")],
            meta={"usage": {"input_tokens": 100}, "cost": {"total": 0.01}},
        ),
        build_message(
            "assistant",
            [text_block("second")],
            meta={"usage": {"input_tokens": 30}, "cost": {"total": 0.02}},
        ),
        hold=0,
    )
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    agent = _agent()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=agent,
        session_base=_totals(0.4, usage={"input_tokens": 50}),
    )
    await asyncio.wait_for(adapter.held.wait(), 2)
    assert agent.steer(_input("steer", "s1"))
    adapter.release.set()
    state = await _wait_for_run_task(manager, run["id"])

    usage = [event for event in state.events if event["type"] == "usage"]
    # The SDK closes the steered segment by repeating its totals before UserMessageEvent.
    assert [event["session_usage"] for event in usage] == [
        {"input_tokens": 150},
        {"input_tokens": 150},
        {"input_tokens": 180},
    ]
    assert [event["session_cost"] for event in usage] == [
        pytest.approx({"total": 0.41}),
        pytest.approx({"total": 0.41}),
        pytest.approx({"total": 0.43}),
    ]


async def test_enqueue_is_refused_once_the_run_has_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(),
    )
    state = await _wait_for_run_task(manager, run["id"])

    # A queue request that looked the run up before it finished must not queue onto it.
    assert not await manager.enqueue(state, _input("late", "q1"))


async def test_stop_between_queued_turns_drops_the_rest_of_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(hold=0)
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    recording = asyncio.Event()
    release_record = asyncio.Event()

    async def record_queued_turn(message: ConversationMessage) -> None:
        # The run is between turns: the agent has no operation a stop could reach.
        if not recording.is_set():
            recording.set()
            await release_record.wait()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(),
        on_queued_turn=record_queued_turn,
    )
    await asyncio.wait_for(adapter.held.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    assert await manager.enqueue(state, _input("a", "q1"))
    adapter.release.set()
    await asyncio.wait_for(recording.wait(), 2)

    assert await manager.enqueue(state, _input("b", "q2"))
    manager.request_cancel(state)
    release_record.set()
    await _wait_for_run_task(manager, state.id)

    assert state.status == "cancelled"
    assert [text_block("b")] not in [request.messages[-1]["content"] for request in adapter.requests]
    announced = [event["message"]["meta"]["input_ids"] for event in state.events if event["type"] == "user_message"]
    assert ["q2"] not in announced


async def test_enqueue_is_refused_while_a_stop_winds_down_and_the_queue_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    cleaning_up = asyncio.Event()
    release_cleanup = asyncio.Event()

    @tool
    async def wait_tool() -> str:
        """Hold cleanup so enqueue refusal during cancellation is observed."""
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning_up.set()
            await release_cleanup.wait()
        return "cancelled"

    adapter = _ScriptedAdapter(
        build_message(
            "assistant",
            [tool_use_block(tool_id="call-1", name="wait_tool", input={})],
            meta={"stop_reason": "tool_use"},
        )
    )
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(tools=[wait_tool]),
    )
    await asyncio.wait_for(started.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    assert await manager.enqueue(state, _input("a", "q1"))

    cancelling = asyncio.create_task(manager.cancel_run(state.id))
    await asyncio.wait_for(cleaning_up.wait(), 2)
    assert not await manager.enqueue(state, _input("b", "q2"))
    release_cleanup.set()
    finished = await asyncio.wait_for(cancelling, 2)

    assert finished is not None
    assert finished["status"] == "cancelled"
    assert len(adapter.requests) == 1
    assert not any(event["type"] == "user_message" for event in state.events)
    assert state.events[-1]["type"] == "cancelled"
    assert not await manager.has_active_run("session-1")


async def test_failure_drops_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(ProviderError("provider failed"), hold=0)
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(),
    )
    await asyncio.wait_for(adapter.held.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    assert await manager.enqueue(state, _input("a", "q1"))

    adapter.release.set()
    await _wait_for_run_task(manager, state.id)

    assert state.status == "failed"
    assert len(adapter.requests) == 1
    assert state.events == [{"seq": 1, "type": "error", "message": "provider failed"}]
    assert not await manager.has_active_run("session-1")


async def test_failed_commit_of_the_queued_turn_is_not_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _ScriptedAdapter(build_message("assistant", [text_block("first")]), hold=0)
    _use_adapter(monkeypatch, adapter)
    original_append = TimelineStore.append_message

    async def fail_queued_commit(self: TimelineStore, session_id: str, message: ConversationMessage) -> None:
        if message.get("meta", {}).get("input_ids") == ["q1"]:
            raise OSError("disk full")
        await original_append(self, session_id, message)

    monkeypatch.setattr(TimelineStore, "append_message", fail_queued_commit)
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(session_dir=tmp_path / "sessions", session_id="session-1"),
    )
    await asyncio.wait_for(adapter.held.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    assert await manager.enqueue(state, _input("a", "q1"))

    adapter.release.set()
    await _wait_for_run_task(manager, state.id)

    assert state.status == "failed"
    assert len(adapter.requests) == 1
    assert [event["type"] for event in state.events] == ["text", "usage", "error"]
    assert state.events[-1]["message"] == "disk full"


# Background job results


def _job_block(job_id: str) -> TextBlock:
    job = {"id": job_id, "tool_use_id": "toolu_1", "name": "bash", "label": "x", "exit_code": 0}
    return text_block("done", meta={"job": job})


def _record_deliveries(jobs: BackgroundJobs) -> list[tuple[list[TextBlock], set[str], bool]]:
    """Install a deliver callback that records the registry state at each call."""

    calls: list[tuple[list[TextBlock], set[str], bool]] = []

    async def deliver() -> None:
        calls.append((list(jobs.pending), set(jobs.in_flight), jobs.suspended))

    jobs.deliver = deliver
    return calls


async def test_run_end_drops_committed_job_results_and_redelivers_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    jobs = manager.jobs_for("s1")
    calls = _record_deliveries(jobs)
    committed, missed = _job_block("job_a"), _job_block("job_b")
    jobs.pending = [committed, missed]
    assert jobs.take_pending() == [committed, missed]

    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=build_message("user", [committed]),
        base_messages=[],
        agent=_agent(),
    )
    await _wait_for_run_task(manager, run["id"])

    assert calls == [([missed], set(), False)]
    assert jobs.pending == [missed]


async def test_a_wake_started_as_the_run_ends_keeps_its_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job finishing between the run's final take and its finish wakes the session at once.

    The ending run must not release the results that wake took, or the next
    delivery would steer them into the wake a second time. The window is
    opened here by a finish that yields to the loop first.
    """

    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    jobs = manager.jobs_for("s1")
    block = _job_block("job_a")
    wakes: list[dict[str, Any]] = []
    steered: list[TextBlock] = []

    async def deliver() -> None:
        if await manager.get_active_run("s1") is None:
            message = build_message("user", jobs.take_pending())
            wakes.append(
                await manager.start_run(
                    cwd="/work",
                    session_id="s1",
                    user_message=message,
                    base_messages=[],
                    agent=_agent(),
                    wake=True,
                )
            )
        else:
            steered.extend(jobs.take_pending())

    jobs.deliver = deliver
    finish_run = manager._finish_run

    async def finish_run_after_a_job(state: RunState, **kwargs: Any) -> None:
        if not state.wake:
            await jobs.notify(block)
        await finish_run(state, **kwargs)

    monkeypatch.setattr(manager, "_finish_run", finish_run_after_a_job)
    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(),
    )
    await _wait_for_run_task(manager, run["id"])
    [wake_run] = wakes
    wake = await _wait_for_run_task(manager, wake_run["id"])

    assert (wake.wake, wake.status, wake.user_message) == (True, "completed", build_message("user", [block]))
    assert steered == []
    assert (jobs.pending, jobs.in_flight, jobs.suspended) == ([], set(), False)


async def test_close_kills_jobs_without_waking_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    async def hang(request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        await asyncio.Event().wait()
        yield MessageDone(build_message("assistant", []))

    _use_adapter(monkeypatch, _Adapter(hang))
    manager = RunManager()
    jobs = manager.jobs_for("s1")
    calls = _record_deliveries(jobs)

    async def run_forever() -> None:
        await asyncio.Event().wait()

    job_task = asyncio.create_task(run_forever())
    jobs.add(
        BackgroundJob(
            id="job_a",
            tool_use_id="toolu_a",
            name="bash",
            label="sleep",
            pid=1,
            started_at="",
            task=job_task,
            kill=lambda: None,
        )
    )
    await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("go"),
        base_messages=[],
        agent=_agent(),
    )
    jobs.pending.append(_job_block("job_b"))

    await manager.aclose()

    # The ending run offered its pending result only with wakes already held.
    assert [suspended for _, _, suspended in calls] == [True]
    assert job_task.cancelled()
    assert jobs.pending == []


async def test_snapshot_never_lists_a_queued_job_result_as_pending_input(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter(hold=0)
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("first"),
        base_messages=[],
        agent=_agent(),
    )
    await asyncio.wait_for(adapter.held.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    assert await manager.enqueue(state, _input("later", "q1"))
    # How a job result reaches a run that refuses it as a steer.
    assert await manager.enqueue(state, build_message("user", [_job_block("job_b")]))

    snapshot = await manager.snapshot_session("session-1")

    assert snapshot is not None
    assert snapshot["pending"]["queue"] == [_input("later", "q1")]
    adapter.release.set()
    await _wait_for_run_task(manager, state.id)


# Agent runs: subagent turns of the server host


def _host(tmp_path: Path, manager: RunManager) -> ServerAgentHost:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return ServerAgentHost(
        runs=manager,
        store=SessionStore(data_dir=tmp_path / "sessions"),
        settings=Settings(providers={}, cwd=str(work), project=str(work)),
        resolved_provider=ResolvedProvider(
            provider_name="openai",
            provider="openai",
            model="gpt-5.5",
            api_key="k",
            api_base=None,
            metadata=resolve_model_metadata(provider="openai", model="gpt-5.5"),
        ),
        session_id="parent",
    )


async def test_child_turn_holds_its_run_until_the_outcome_is_saved_then_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_adapter(monkeypatch, _ScriptedAdapter())
    manager = RunManager()
    host = _host(tmp_path, manager)
    saving = asyncio.Event()
    release_save = asyncio.Event()
    saved: list[ChildOutcome] = []

    async def on_complete(outcome: ChildOutcome) -> None:
        saving.set()
        await release_save.wait()
        saved.append(outcome)

    async with manager.subscribe() as published:
        turn = host.start_turn(
            _agent(), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
        )
        await asyncio.wait_for(saving.wait(), 5)
        # The child turn is over, but its outcome is not saved yet.
        while_saving = await manager.active_run_info("parent/toolu_1")
        published_while_saving = [published.get_nowait()["type"] for _ in range(published.qsize())]
        release_save.set()
        await asyncio.wait_for(turn.task, 5)
        published_after = [published.get_nowait()["type"] for _ in range(published.qsize())]

    assert while_saving is not None
    assert while_saving["status"] == "running"
    assert published_while_saving == ["run_started"]
    assert [outcome.status for outcome in saved] == ["completed"]
    assert published_after == ["run_finished"]
    assert not await manager.has_active_run("parent/toolu_1")


async def test_child_turn_cancel_before_the_run_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = _ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    host = _host(tmp_path, manager)
    child = _agent()
    outcomes: list[ChildOutcome] = []

    async def on_complete(outcome: ChildOutcome) -> None:
        outcomes.append(outcome)

    turn = host.start_turn(child, "find it", session_id="toolu_1", description="Find it", on_complete=on_complete)
    turn.cancel()
    events = [event async for event in turn.events]

    assert adapter.requests == []
    assert events == [CancelledEvent()]
    [outcome] = outcomes
    assert (outcome.status, outcome.error, outcome.tool_calls) == ("cancelled", "cancelled", 0)
    assert turn.state is not None
    assert turn.state.status == "cancelled"


async def test_child_turn_that_cannot_start_fails_with_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = _ScriptedAdapter()
    _use_adapter(monkeypatch, adapter)
    manager = RunManager()
    host = _host(tmp_path, manager)
    child = _agent()
    outcomes: list[ChildOutcome] = []

    async def failing_totals(*_: object) -> None:
        raise OSError("disk gone")

    async def on_complete(outcome: ChildOutcome) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(SessionStore, "load_totals", failing_totals)
    turn = host.start_turn(child, "find it", session_id="toolu_1", description="Find it", on_complete=on_complete)
    events = [event async for event in turn.events]

    assert events == []
    assert adapter.requests == []
    [outcome] = outcomes
    assert (outcome.status, outcome.error) == ("failed", "disk gone")
    assert turn.outcome is outcome
    assert await manager.get_active_run("parent/toolu_1") is None
