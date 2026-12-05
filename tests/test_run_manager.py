"""Tests for in-process run management."""

from __future__ import annotations

import asyncio
import gc
from pathlib import Path
from typing import Any, cast, override

import pytest
from conftest import FakeAgent

from mycode import (
    Agent,
    CancelledEvent,
    ErrorEvent,
    RetryEvent,
    TextEvent,
    ToolContext,
    ToolDoneEvent,
    ToolOutputEvent,
    ToolStartEvent,
    UsageEvent,
    UserMessageEvent,
    build_message,
    text_block,
    tool,
)
from mycode.messages import ConversationMessage, TextBlock, tool_use_block, user_text_message
from mycode.models import resolve_model_metadata
from mycode.providers.base import MessageDone
from mycode.usage import Usage
from mycode_cli.background import BackgroundJob, BackgroundJobs
from mycode_cli.config import PermissionConfig, ResolvedProvider, Settings
from mycode_cli.permissions import PERMISSION_DENIED_BY_USER_OUTPUT, ToolReviewRequest, build_permission_hooks
from mycode_cli.server.routers.chat import _session_review
from mycode_cli.server.run_manager import ActiveRunError, RunManager, RunState, ServerAgentHost
from mycode_cli.server.schemas import RunStatus
from mycode_cli.sessions import SessionStore, SessionTotals
from mycode_cli.workspace import ChildOutcome

pytestmark = pytest.mark.asyncio


class ChatOnlyAgent(FakeAgent):
    """Base for chat fakes; compact runs never reach them."""

    async def acompact(self) -> ConversationMessage:
        raise NotImplementedError


class BlockingAgent(ChatOnlyAgent):
    def __init__(self) -> None:
        self.cancelled = False
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.cancelled = True
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        text = user_input["content"][0]["text"] if isinstance(user_input, dict) else user_input
        yield TextEvent(delta=f"reply:{text}")
        await self.release.wait()
        if self.cancelled:
            yield CancelledEvent()


class SimpleAgent(ChatOnlyAgent):
    def cancel(self) -> None:
        return None

    async def achat(self, user_input, on_persist=None):
        text = user_input["content"][0]["text"] if isinstance(user_input, dict) else user_input
        yield TextEvent(delta=f"reply:{text}")


class RetryingAgent(SimpleAgent):
    @override
    async def achat(self, user_input, on_persist=None):
        yield RetryEvent(attempt=2, max_attempts=3, delay_seconds=1.0, reason="http_status", message="overloaded")
        async for event in super().achat(user_input):
            yield event


class ToolOutputAgent(ChatOnlyAgent):
    def __init__(self, *, block_before_done: bool = False) -> None:
        self.block_before_done = block_before_done
        self.output_sent = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield ToolStartEvent(tool_call={"type": "tool_use", "id": "call-1", "name": "bash", "input": {}})
        yield ToolOutputEvent(tool_use_id="call-1", output="a" * 8)
        yield ToolOutputEvent(tool_use_id="call-1", output="b" * 8)
        self.output_sent.set()
        if self.block_before_done:
            await self.release.wait()
        yield ToolDoneEvent(tool_use_id="call-1", output="final", is_error=False)


async def _wait_for_run_task(manager: RunManager, run_id: str) -> RunState:
    state = await manager.get_run(run_id)
    assert state is not None
    assert state.task is not None
    await state.task
    return state


def _totals(cost: float | None, usage: Usage | None = None) -> SessionTotals:
    return SessionTotals(usage=usage or {}, cost={"total": cost} if cost is not None else None)


class UsageAgent(ChatOnlyAgent):
    def __init__(self, turn_cost: float | None) -> None:
        self.turn_cost = turn_cost

    def cancel(self) -> None:
        return None

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield UsageEvent(
            context_tokens=100,
            turn_usage={"input_tokens": 100, "output_tokens": 10},
            turn_cost={"total": self.turn_cost} if self.turn_cost is not None else None,
            turn_duration_ms=None,
        )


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
    session_cost_base: float | None,
    turn_cost: float | None,
    expected: float | None,
) -> None:
    manager = RunManager()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=UsageAgent(turn_cost),
        session_base=_totals(session_cost_base, usage={"input_tokens": 50}),
    )
    state = await _wait_for_run_task(manager, run["id"])

    usage_events = [event for event in state.events if event["type"] == "usage"]
    expected_cost = pytest.approx({"total": expected}) if expected is not None else None
    assert usage_events[0]["session_usage"] == {"input_tokens": 150, "output_tokens": 10}
    assert usage_events[0].get("session_cost") == expected_cost
    assert state.session_totals.cost == expected_cost
    assert usage_events[0]["model"] == "test-model"
    assert usage_events[0]["context_window"] == 1_000


# Chat runs and reconnect state


async def test_snapshot_includes_user_message_and_pending_events() -> None:
    manager = RunManager()
    agent = BlockingAgent()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "build feature"}]},
        base_messages=[{"role": "assistant", "content": [{"type": "text", "text": "Earlier"}]}],
        agent=agent,
    )

    snapshot = None
    for _ in range(100):
        snapshot = await manager.snapshot_session("session-1")
        if snapshot and snapshot["pending_events"]:
            break
        await asyncio.sleep(0.01)

    assert snapshot is not None
    assert snapshot["run"]["id"] == run["id"]
    assert snapshot["messages"] == [
        {"role": "assistant", "content": [{"type": "text", "text": "Earlier"}]},
        {"role": "user", "content": [{"type": "text", "text": "build feature"}]},
    ]
    assert snapshot["pending_events"] == [{"seq": 1, "type": "text", "delta": "reply:build feature"}]

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])


class WireShapeAgent(ChatOnlyAgent):
    """Yields SDK events carrying fields the web API does not send, then waits."""

    def __init__(self) -> None:
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield ToolStartEvent(
            tool_call={
                "type": "tool_use",
                "id": "call-1",
                "name": "read",
                "input": {"path": "shot.png"},
                "meta": {"native": {"signature": "sig"}},
            }
        )
        yield ToolDoneEvent(
            tool_use_id="call-1",
            output="read shot.png",
            is_error=False,
            content=[{"type": "image", "data": "aGk=", "mime_type": "image/png"}],
        )
        yield UsageEvent(context_tokens=None, turn_usage={}, turn_cost=None, turn_duration_ms=None)
        self.sent.set()
        await self.release.wait()


async def test_reconnect_snapshot_replays_events_in_their_live_shape() -> None:
    manager = RunManager()
    agent = WireShapeAgent()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "look"}]},
        base_messages=[],
        agent=agent,
    )
    await agent.sent.wait()

    snapshot = await manager.snapshot_session("session-1")
    assert snapshot is not None
    pending = snapshot["pending_events"]
    assert pending == [
        {"seq": 1, "type": "tool_start", "tool_call": {"id": "call-1", "name": "read", "input": {"path": "shot.png"}}},
        {"seq": 2, "type": "tool_done", "tool_use_id": "call-1", "output": "read shot.png", "is_error": False},
        {
            "seq": 3,
            "type": "usage",
            "context_window": 1_000,
            "model": "test-model",
            "turn_usage": {},
        },
    ]

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])
    live = [event async for event in manager.stream_events(run["id"], after=0)]
    assert live == pending


async def test_stream_events_respects_after_and_finishes() -> None:
    manager = RunManager()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "done"}]},
        base_messages=[],
        agent=RetryingAgent(),
    )

    await _wait_for_run_task(manager, run["id"])

    events = [event async for event in manager.stream_events(run["id"], after=0)]
    assert events == [{"seq": 1, "type": "text", "delta": "reply:done"}]

    events_after_first = [event async for event in manager.stream_events(run["id"], after=1)]
    assert events_after_first == []


async def test_completed_tool_keeps_final_result_without_live_history() -> None:
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "run"}]},
        base_messages=[],
        agent=ToolOutputAgent(),
    )

    state = await _wait_for_run_task(manager, run["id"])

    assert [(event["seq"], event["type"]) for event in state.events] == [
        (1, "tool_start"),
        (4, "tool_done"),
    ]


class NestedOutputAgent(ChatOnlyAgent):
    """A python call whose code runs a streaming nested call, then waits."""

    def __init__(self) -> None:
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield ToolStartEvent(tool_call={"type": "tool_use", "id": "p1", "name": "python", "input": {}})
        yield ToolOutputEvent(tool_use_id="p1", output="printed\n")
        yield ToolStartEvent(
            tool_call={"type": "tool_use", "id": "p1/1", "name": "bash", "input": {}}, parent_tool_use_id="p1"
        )
        yield ToolOutputEvent(tool_use_id="p1/1", output="nested\n", parent_tool_use_id="p1")
        yield ToolDoneEvent(tool_use_id="p1/1", output="nested", is_error=False, parent_tool_use_id="p1")
        self.sent.set()
        await self.release.wait()


async def test_nested_tool_done_drops_only_its_own_live_output() -> None:
    manager = RunManager()
    agent = NestedOutputAgent()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("run"),
        base_messages=[],
        agent=agent,
    )
    await agent.sent.wait()

    snapshot = await manager.snapshot_session("session-1")
    assert snapshot is not None
    assert snapshot["pending_events"] == [
        {"seq": 1, "type": "tool_start", "tool_call": {"id": "p1", "name": "python", "input": {}}},
        {"seq": 2, "type": "tool_output", "tool_use_id": "p1", "output": "printed\n"},
        {
            "seq": 3,
            "type": "tool_start",
            "tool_call": {"id": "p1/1", "name": "bash", "input": {}},
            "parent_tool_use_id": "p1",
        },
        {
            "seq": 5,
            "type": "tool_done",
            "tool_use_id": "p1/1",
            "output": "nested",
            "is_error": False,
            "parent_tool_use_id": "p1",
        },
    ]

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])


async def test_reconnect_buffer_reports_eviction_as_a_seq_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_TOOL_OUTPUT_BUFFER_BYTES", 10)
    manager = RunManager()
    agent = ToolOutputAgent(block_before_done=True)
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "run"}]},
        base_messages=[],
        agent=agent,
    )

    await asyncio.wait_for(agent.output_sent.wait(), timeout=1)
    snapshot = await manager.snapshot_session("session-1")

    assert snapshot is not None
    assert snapshot["pending_events"] == [{"seq": 3, "type": "tool_output", "tool_use_id": "call-1", "output": "b" * 8}]

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])


class CommittingAgent(ChatOnlyAgent):
    """Chat fake that commits through ``on_persist`` like the SDK: each message
    before the events that follow it. It pauses after each of its two steps."""

    def __init__(self) -> None:
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()

    def cancel(self) -> None:
        return None

    async def _pause(self) -> None:
        self.paused.set()
        await self.resume.wait()
        self.resume.clear()

    async def achat(self, user_input, on_persist=None):
        assert on_persist is not None
        await on_persist(user_input)
        yield TextEvent(delta="a")
        await on_persist(ASSISTANT_WITH_TOOL)
        yield UsageEvent(context_tokens=None, turn_usage={}, turn_cost=None, turn_duration_ms=None)
        yield ToolStartEvent(tool_call={"type": "tool_use", "id": "call-1", "name": "bash", "input": {}})
        yield ToolDoneEvent(tool_use_id="call-1", output="ok", is_error=False)
        await on_persist(TOOL_RESULT)
        yield TextEvent(delta="b")
        await self._pause()
        await on_persist(STEER)
        yield UsageEvent(context_tokens=None, turn_usage={}, turn_cost=None, turn_duration_ms=None)
        yield UserMessageEvent(message=STEER)
        yield TextEvent(delta="c")
        await self._pause()


ASSISTANT_WITH_TOOL: ConversationMessage = {
    "role": "assistant",
    "content": [{"type": "text", "text": "a"}, {"type": "tool_use", "id": "call-1", "name": "bash", "input": {}}],
}
TOOL_RESULT: ConversationMessage = {
    "role": "user",
    "content": [{"type": "tool_result", "tool_use_id": "call-1", "output": "ok", "is_error": False}],
}
STEER: ConversationMessage = {
    "role": "user",
    "content": [{"type": "text", "text": "now"}],
    "meta": {"steer": True, "input_ids": ["s1"]},
}


async def test_snapshot_history_ends_at_the_last_committed_user_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mycode_cli.server.run_manager.RUN_EVENT_BUFFER_SIZE", 2)
    manager = RunManager()
    agent = CommittingAgent()
    user_message: ConversationMessage = {"role": "user", "content": [{"type": "text", "text": "run"}]}
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_message,
        base_messages=[{"role": "assistant", "content": [{"type": "text", "text": "Earlier"}]}],
        agent=agent,
    )

    async def snapshot_at_pause() -> dict[str, Any]:
        await asyncio.wait_for(agent.paused.wait(), 2)
        agent.paused.clear()
        snapshot = await manager.snapshot_session("session-1")
        assert snapshot is not None
        return snapshot

    # The events of the first step are evicted; the history covers them, and
    # only the events after the tool result replay onto it.
    snapshot = await snapshot_at_pause()
    assert snapshot["messages"][1:] == [user_message, ASSISTANT_WITH_TOOL, TOOL_RESULT]
    assert snapshot["pending_events"] == [{"seq": 5, "type": "text", "delta": "b"}]
    agent.resume.set()

    # A steer joins the history with its announcement, which the client
    # applies as the start of a segment, so the events replay from there.
    snapshot = await snapshot_at_pause()
    assert snapshot["messages"][4:] == [STEER]
    assert snapshot["pending_events"] == [{"seq": 8, "type": "text", "delta": "c"}]
    agent.resume.set()
    await _wait_for_run_task(manager, run["id"])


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


async def test_same_session_cannot_start_second_run() -> None:
    manager = RunManager()
    first_agent = BlockingAgent()

    first = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "first"}]},
        base_messages=[],
        agent=first_agent,
    )

    with pytest.raises(ActiveRunError):
        await manager.start_run(
            cwd="/work",
            session_id="session-1",
            user_message={"role": "user", "content": [{"type": "text", "text": "second"}]},
            base_messages=[],
            agent=BlockingAgent(),
        )

    first_agent.release.set()
    await _wait_for_run_task(manager, first["id"])


async def test_cancel_only_marks_target_run_cancelled() -> None:
    manager = RunManager()
    first_agent = BlockingAgent()
    second_agent = BlockingAgent()

    first = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "first"}]},
        base_messages=[],
        agent=first_agent,
    )
    second = await manager.start_run(
        cwd="/work",
        session_id="session-2",
        user_message={"role": "user", "content": [{"type": "text", "text": "second"}]},
        base_messages=[],
        agent=second_agent,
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

    await _wait_for_run_task(manager, first["id"])

    updated_first = await manager.get_run(first["id"])
    updated_second = await manager.get_run(second["id"])
    assert updated_first is not None
    assert updated_first.status == "cancelled"
    assert updated_second is not None
    assert updated_second.status == "running"

    second_agent.release.set()
    assert updated_second.task is not None
    await updated_second.task


class CancelledAchatAgent(ChatOnlyAgent):
    """Agent whose achat raises ``CancelledError`` mid-stream.

    Mirrors the historical ``_compact`` cancellation path that used to leak
    past ``except Exception`` and leave ``_finish_run`` uncalled.
    """

    def cancel(self) -> None:
        return None

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield TextEvent(delta="partial")
        raise asyncio.CancelledError


async def test_cancelled_error_in_agent_still_finalizes_run() -> None:
    manager = RunManager()
    agent = CancelledAchatAgent()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
        base_messages=[],
        agent=agent,
    )

    await _wait_for_run_task(manager, run["id"])

    final = await manager.get_run(run["id"])
    assert final is not None
    assert final.status == "cancelled"
    assert final.error is None
    assert [event["type"] for event in final.events] == ["text", "cancelled"]
    # Active-session lock must be released so the next /api/chat does not 409.
    assert not await manager.has_active_run("session-1")


class PersistFailAfterCancelAgent(ChatOnlyAgent):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield TextEvent(delta="partial")
        self.started.set()
        await self.release.wait()
        raise OSError()


async def test_persist_failure_after_cancel_marks_run_failed() -> None:
    manager = RunManager()
    agent = PersistFailAfterCancelAgent()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=agent,
    )
    await asyncio.wait_for(agent.started.wait(), 2)

    finished = await manager.cancel_run(run["id"])
    assert finished is not None
    assert finished["status"] == "failed"

    state = await manager.get_run(run["id"])
    assert state is not None
    assert state.status == "failed"
    assert state.events[-1]["type"] == "error"
    assert not any(event["type"] == "cancelled" for event in state.events)
    assert not await manager.has_active_run("session-1")


# Permission decisions


class ReviewAgent(ChatOnlyAgent):
    """Fake agent that requests one permission decision mid-stream."""

    def __init__(self, manager: RunManager, session_id: str, *, agent: str | None = None) -> None:
        self.manager = manager
        self.session_id = session_id
        # The subagent the request comes from.
        self.agent = agent
        self.cancelled = False
        self.decision: str | None = None

    def cancel(self) -> None:
        self.cancelled = True

    async def achat(self, user_input, on_persist=None):
        del user_input
        yield TextEvent(delta="before")
        self.decision = await self.manager.request_decision(
            session_id=self.session_id,
            tool_call_id="call-1",
            tool_name="bash",
            preview="ls",
            agent=self.agent,
        )
        yield TextEvent(delta=f"after:{self.decision}")


async def _wait_for_event(manager: RunManager, run_id: str, event_type: str) -> dict[str, object]:
    try:
        async with asyncio.timeout(2):
            async for event in manager.stream_events(run_id, after=0):
                if event.get("type") == event_type:
                    return event
    except TimeoutError as exc:
        raise AssertionError(f"{event_type!r} never emitted") from exc

    raise AssertionError(f"{event_type!r} never emitted")


async def test_request_decision_allow_resumes_agent() -> None:
    manager = RunManager()
    agent = ReviewAgent(manager, "session-1")

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=agent,
    )

    request = await _wait_for_event(manager, run["id"], "permission_request")
    assert request["tool_use_id"] == "call-1"
    assert request["tool_name"] == "bash"
    assert request["preview"] == "ls"

    resolved = await manager.resolve_decision(run["id"], str(request["request_id"]), "allow")
    assert resolved is True

    state = await _wait_for_run_task(manager, run["id"])

    assert agent.decision == "allow"
    types = [event["type"] for event in state.events]
    assert types == ["text", "permission_request", "permission_resolved", "text"]
    resolved_event = next(event for event in state.events if event["type"] == "permission_resolved")
    assert resolved_event["decision"] == "allow"
    assert resolved_event["request_id"] == request["request_id"]
    assert state.pending_decisions == {}


async def test_request_decision_deny_returns_deny(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = RunManager()
    calls: list[str] = []

    @tool
    def probe() -> str:
        """Must not execute after user denial."""
        calls.append("executed")
        return "unexpected"

    async def review(request: ToolReviewRequest):
        return await manager.request_decision(
            session_id="session-1",
            tool_call_id=request.tool_call_id,
            tool_name=request.tool_name,
            preview=request.preview,
        )

    settings = Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        config_paths=[],
        permission=PermissionConfig(level="readonly", mode="ask"),
    )
    agent = Agent(
        model="test",
        provider="openai",
        tools=[probe],
        max_turns=1,
        hooks=build_permission_hooks(settings, skills=[], review=review),
    )

    class Adapter:
        async def stream_turn(self, _request):
            yield MessageDone(
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call-1", "name": "probe", "input": {}}],
                    "meta": {"stop_reason": "tool_use"},
                }
            )

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _: Adapter())

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=agent,
    )

    request = await _wait_for_event(manager, run["id"], "permission_request")
    assert await manager.resolve_decision(run["id"], str(request["request_id"]), "deny") is True

    state = await _wait_for_run_task(manager, run["id"])

    assert calls == []
    done = next(event for event in state.events if event["type"] == "tool_done")
    assert done["output"] == PERMISSION_DENIED_BY_USER_OUTPUT
    assert done["is_error"] is True
    resolved_event = next(event for event in state.events if event["type"] == "permission_resolved")
    assert resolved_event["decision"] == "deny"
    assert [event["type"] for event in state.events][-1] == "cancelled"
    assert state.status == "cancelled"
    assert state.error is None
    assert not await manager.has_active_run("session-1")


async def test_nested_call_events_and_review_name_their_parent_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = RunManager()

    @tool
    def probe() -> str:
        """Needs approval."""
        return "probed"

    @tool(name="python")
    async def python(ctx: ToolContext, description: str, code: str) -> str:
        """Calls probe from its code."""
        return (await ctx.acall(probe, {})).output

    settings = Settings(
        providers={},
        cwd=str(tmp_path),
        project=str(tmp_path),
        config_paths=[],
        permission=PermissionConfig(level="readonly", mode="ask"),
    )
    agent = Agent(
        model="test",
        provider="openai",
        tools=[python, probe],
        max_turns=1,
        hooks=build_permission_hooks(settings, skills=[], review=_session_review(manager, "session-1")),
    )
    call = tool_use_block(tool_id="call-1", name="python", input={"description": "Probe it", "code": "x"})

    class Adapter:
        async def stream_turn(self, _request):
            yield MessageDone(build_message("assistant", [call], meta={"stop_reason": "tool_use"}))

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _: Adapter())

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("hi"),
        base_messages=[],
        agent=agent,
    )
    request = await _wait_for_event(manager, run["id"], "permission_request")
    await manager.resolve_decision(run["id"], str(request["request_id"]), "allow")
    state = await _wait_for_run_task(manager, run["id"])

    assert (request["tool_use_id"], request["tool_name"], request["script"]) == ("call-1/1", "probe", "Probe it")
    assert "agent" not in request
    tool_events = [
        (event["type"], event.get("tool_use_id") or event["tool_call"]["id"], event.get("parent_tool_use_id"))
        for event in state.events
        if event["type"].startswith("tool_")
    ]
    assert tool_events == [
        ("tool_start", "call-1", None),
        ("tool_start", "call-1/1", "call-1"),
        ("tool_done", "call-1/1", "call-1"),
        ("tool_done", "call-1", None),
    ]
    assert next(event for event in state.events if event["type"] == "tool_done")["output"] == "probed"


async def test_cancel_run_unblocks_pending_decision_as_deny() -> None:
    manager = RunManager()
    agent = ReviewAgent(manager, "session-1")

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=agent,
    )

    await _wait_for_event(manager, run["id"], "permission_request")
    await manager.cancel_run(run["id"])

    state = await _wait_for_run_task(manager, run["id"])

    assert agent.cancelled is True
    assert agent.decision == "deny"
    resolved_event = next(event for event in state.events if event["type"] == "permission_resolved")
    assert resolved_event["decision"] == "deny"
    assert [event["type"] for event in state.events][-1] == "cancelled"
    assert state.pending_decisions == {}


class CleanupAgent(ChatOnlyAgent):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancel_requested = asyncio.Event()
        self.cleaning_up = asyncio.Event()
        self.release_cleanup = asyncio.Event()
        self.cleaned_up = False

    def cancel(self) -> None:
        self.cancel_requested.set()

    async def achat(self, user_input, on_persist=None):
        self.started.set()
        await self.cancel_requested.wait()
        self.cleaning_up.set()
        await self.release_cleanup.wait()
        self.cleaned_up = True
        yield CancelledEvent()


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

    class ToolAdapter:
        async def stream_turn(self, request):
            yield MessageDone(
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call-1", "name": "wait_tool", "input": {}}],
                    "meta": {"stop_reason": "tool_use"},
                }
            )

    monkeypatch.setattr("mycode.agent.get_provider_adapter", lambda _: ToolAdapter())
    manager = RunManager()
    agent = Agent(provider="anthropic", model="test-model", api_key="test-key", tools=[wait_tool])
    run = await manager.start_run(
        cwd="/work", session_id="s1", user_message={"role": "user", "content": []}, base_messages=[], agent=agent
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


async def test_close_cancels_all_runs_and_waits_for_cleanup() -> None:
    manager = RunManager()
    agent = CleanupAgent()
    review = ReviewAgent(manager, "review")
    run = await manager.start_run(
        cwd="/work", session_id="s1", user_message={"role": "user", "content": []}, base_messages=[], agent=agent
    )
    review_run = await manager.start_run(
        cwd="/work", session_id="review", user_message={"role": "user", "content": []}, base_messages=[], agent=review
    )
    await _wait_for_event(manager, review_run["id"], "permission_request")
    closing = asyncio.create_task(manager.aclose())
    await asyncio.wait_for(agent.cleaning_up.wait(), 2)
    try:
        await _wait_for_event(manager, review_run["id"], "permission_resolved")
        assert review.cancelled
        assert review.decision == "deny"
        assert not closing.done()
    finally:
        agent.release_cleanup.set()
        await asyncio.wait_for(closing, 2)
    assert agent.cleaned_up
    assert await manager.get_run(run["id"]) is None
    assert not await manager.has_active_run("s1")


async def test_close_does_not_enter_a_queued_agent_turn() -> None:
    manager = RunManager()
    agent = CleanupAgent()
    await manager.start_run(
        cwd="/work", session_id="s1", user_message={"role": "user", "content": []}, base_messages=[], agent=agent
    )
    async with asyncio.timeout(2):
        await manager.aclose()
    assert not agent.started.is_set()


async def test_resolve_decision_returns_false_for_unknown_request() -> None:
    manager = RunManager()
    agent = ReviewAgent(manager, "session-1")

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
        base_messages=[],
        agent=agent,
    )

    await _wait_for_event(manager, run["id"], "permission_request")
    assert await manager.resolve_decision(run["id"], "missing-id", "allow") is False
    assert await manager.resolve_decision("missing-run", "any", "allow") is False

    # Resolve the real one so the run can finish cleanly.
    state = await manager.get_run(run["id"])
    assert state is not None
    assert state.task is not None
    request = next(event for event in state.events if event["type"] == "permission_request")
    await manager.resolve_decision(run["id"], str(request["request_id"]), "allow")
    await state.task


async def test_finished_run_stays_available_for_reconnect_window() -> None:
    manager = RunManager()

    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "done"}]},
        base_messages=[],
        agent=SimpleAgent(),
    )

    await _wait_for_run_task(manager, run["id"])

    finished = await manager.get_run(run["id"])
    assert finished is not None
    assert finished.status == "completed"
    assert await manager.snapshot_session("session-1") is None


# Compact runs


class CompactAgent(FakeAgent):
    """Fake compact agent that resolves once released, honoring cancel."""

    def __init__(self) -> None:
        self.cancelled = False
        self.compacted = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        self.cancelled = True
        self.release.set()

    async def achat(self, user_input, on_persist=None):
        del user_input
        raise NotImplementedError
        yield  # unreached; makes this an async generator

    async def acompact(self) -> ConversationMessage:
        self.started.set()
        await self.release.wait()
        if self.cancelled:
            raise asyncio.CancelledError
        self.compacted = True
        return {"role": "compact", "content": [{"type": "text", "text": "SUMMARY"}], "meta": {"cost": {"total": 0.1}}}


@pytest.mark.parametrize("session_cost_base", [None, 0.0, 0.4])
async def test_compact_run_snapshot_has_kind_and_no_user_message(session_cost_base: float | None) -> None:
    manager = RunManager()
    agent = CompactAgent()
    base: list[ConversationMessage] = [{"role": "user", "content": [{"type": "text", "text": "earlier"}]}]
    completed: list[str] = []

    async def on_complete(session_id: str) -> None:
        completed.append(session_id)

    run = await manager.start_compact(
        cwd="/work",
        session_id="session-1",
        base_messages=base,
        agent=agent,
        session_base=_totals(session_cost_base),
        on_complete=on_complete,
    )
    assert run["kind"] == "compact"
    assert run["status"] == "running"

    snapshot = await manager.snapshot_session("session-1")
    assert snapshot is not None
    assert snapshot["run"]["kind"] == "compact"
    assert snapshot["messages"] == base
    assert snapshot["pending_events"] == []
    assert snapshot["totals"] == _totals(session_cost_base)

    agent.release.set()
    state = await _wait_for_run_task(manager, run["id"])

    assert agent.compacted is True
    assert state.status == "completed"
    assert state.events == [{"seq": 1, "type": "compact", "trigger": "manual"}]
    assert state.session_totals.cost == pytest.approx({"total": (session_cost_base or 0.0) + 0.1})
    assert completed == ["session-1"]
    assert not await manager.has_active_run("session-1")


async def test_compact_run_failure_emits_error_and_fails() -> None:
    manager = RunManager()
    completed: list[str] = []

    async def on_complete(session_id: str) -> None:
        completed.append(session_id)

    class FailingCompactAgent(CompactAgent):
        @override
        async def acompact(self) -> ConversationMessage:
            raise ValueError("nothing to compact")

    run = await manager.start_compact(
        cwd="/work",
        session_id="session-1",
        base_messages=[],
        agent=FailingCompactAgent(),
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


async def test_compact_run_cancellation_emits_cancelled_not_compact() -> None:
    manager = RunManager()
    agent = CompactAgent()

    run = await manager.start_compact(
        cwd="/work", session_id="session-1", base_messages=[], agent=agent, session_base=_totals(0.4)
    )
    await asyncio.wait_for(agent.started.wait(), 2)
    cancelled = await manager.cancel_run(run["id"])
    assert cancelled is not None
    assert cancelled["status"] == "cancelled"
    assert cancelled["kind"] == "compact"
    assert "error" not in cancelled

    state = await _wait_for_run_task(manager, run["id"])
    assert agent.compacted is False
    assert state.events == [{"seq": 1, "type": "cancelled"}]
    assert state.session_totals == _totals(0.4)
    assert state.error is None
    assert not await manager.has_active_run("session-1")


async def test_chat_and_compact_conflict_on_same_session() -> None:
    manager = RunManager()
    agent = CompactAgent()

    run = await manager.start_compact(cwd="/work", session_id="session-1", base_messages=[], agent=agent)

    with pytest.raises(ActiveRunError):
        await manager.start_run(
            cwd="/work",
            session_id="session-1",
            user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
            base_messages=[],
            agent=SimpleAgent(),
        )
    with pytest.raises(ActiveRunError):
        await manager.start_compact(cwd="/work", session_id="session-1", base_messages=[], agent=CompactAgent())

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])


# Steers and queue


def _input(text: str, input_id: str) -> ConversationMessage:
    return {"role": "user", "content": [{"type": "text", "text": text}], "meta": {"input_id": input_id}}


class QueueAgent(ChatOnlyAgent):
    """Chat fake that accepts steers; its first turn waits for release."""

    def __init__(self) -> None:
        self.inputs: list[str | ConversationMessage] = []
        self.steers: list[ConversationMessage] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def cancel(self) -> None:
        return None

    @override
    def steer(self, message: ConversationMessage) -> bool:
        self.steers.append(message)
        return True

    @override
    def pending_steers(self) -> list[ConversationMessage]:
        return list(self.steers)

    async def achat(self, user_input, on_persist=None):
        self.inputs.append(user_input)
        if len(self.inputs) == 1:
            self.started.set()
            await self.release.wait()
        yield TextEvent(delta="reply")


async def _start_queue_run(manager: RunManager, agent: QueueAgent) -> RunState:
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "first"}]},
        base_messages=[],
        agent=agent,
    )
    await asyncio.wait_for(agent.started.wait(), 2)
    state = await manager.get_run(run["id"])
    assert state is not None
    return state


async def test_queue_continues_the_run_on_the_same_agent_with_one_merged_message() -> None:
    manager = RunManager()
    agent = QueueAgent()
    state = await _start_queue_run(manager, agent)

    assert await manager.enqueue(state, _input("a", "q1"))
    assert await manager.enqueue(state, _input("b", "q2"))
    assert state.agent.steer(_input("now", "s1"))
    snapshot = await manager.snapshot_session("session-1")
    assert snapshot is not None
    assert snapshot["pending"] == {"steers": [_input("now", "s1")], "queue": [_input("a", "q1"), _input("b", "q2")]}

    agent.release.set()
    await _wait_for_run_task(manager, state.id)

    merged = {
        "role": "user",
        "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        "meta": {"input_ids": ["q1", "q2"]},
    }
    assert agent.inputs[1] == merged
    assert [event["type"] for event in state.events] == ["text", "user_message", "text"]
    assert state.events[1]["message"] == merged
    assert state.status == "completed"
    assert state.queue == []
    assert not await manager.has_active_run("session-1")
    assert not await manager.enqueue(state, _input("late", "q3"))


async def test_message_queued_during_a_queued_turn_runs_as_a_third_turn() -> None:
    class HeldContinuationAgent(QueueAgent):
        def __init__(self) -> None:
            super().__init__()
            self.announced = asyncio.Event()
            self.release_continuation = asyncio.Event()

        @override
        async def achat(self, user_input, on_persist=None):
            async for event in super().achat(user_input):
                yield event
            if len(self.inputs) == 2:
                self.announced.set()
                await self.release_continuation.wait()

    manager = RunManager()
    agent = HeldContinuationAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    agent.release.set()
    await asyncio.wait_for(agent.announced.wait(), 2)
    assert [event["type"] for event in state.events] == ["text", "user_message", "text"]
    assert await manager.enqueue(state, _input("b", "q2"))

    agent.release_continuation.set()
    await _wait_for_run_task(manager, state.id)

    third = {"role": "user", "content": [{"type": "text", "text": "b"}], "meta": {"input_ids": ["q2"]}}
    assert agent.inputs[2:] == [third]
    assert [event["type"] for event in state.events] == ["text", "user_message", "text", "user_message", "text"]
    assert state.events[3]["message"] == third
    assert state.status == "completed"
    assert state.queue == []
    assert not await manager.has_active_run("session-1")


async def test_sdk_user_message_advances_the_session_base() -> None:
    class SteeredAgent(ChatOnlyAgent):
        def cancel(self) -> None:
            return None

        async def achat(self, user_input, on_persist=None):
            yield UsageEvent(
                turn_usage={"input_tokens": 100}, turn_cost={"total": 0.01}, context_tokens=None, turn_duration_ms=None
            )
            # The SDK closes the steered segment by repeating its totals.
            yield UsageEvent(
                turn_usage={"input_tokens": 100}, turn_cost={"total": 0.01}, context_tokens=None, turn_duration_ms=None
            )
            yield UserMessageEvent(message=_input("steer", "s1"))
            yield UsageEvent(
                turn_usage={"input_tokens": 30}, turn_cost={"total": 0.02}, context_tokens=None, turn_duration_ms=None
            )

    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message={"role": "user", "content": [{"type": "text", "text": "first"}]},
        base_messages=[],
        agent=SteeredAgent(),
        session_base=_totals(0.4, usage={"input_tokens": 50}),
    )
    state = await _wait_for_run_task(manager, run["id"])

    usage = [event for event in state.events if event["type"] == "usage"]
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


async def test_cancel_before_queue_continuation_drops_the_queue() -> None:
    class StopAwareAgent(QueueAgent):
        def __init__(self) -> None:
            super().__init__()
            self.cancel_requested = asyncio.Event()

        @override
        def cancel(self) -> None:
            self.cancel_requested.set()

    manager = RunManager()
    agent = StopAwareAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    cancelling = asyncio.create_task(manager.cancel_run(state.id))
    await asyncio.wait_for(agent.cancel_requested.wait(), 2)
    assert not await manager.enqueue(state, _input("b", "q2"))
    # The SDK turn ends normally after the stop request landed.
    agent.release.set()
    finished = await asyncio.wait_for(cancelling, 2)

    assert finished is not None
    assert finished["status"] == "cancelled"
    assert len(agent.inputs) == 1
    assert [event["type"] for event in state.events] == ["text", "cancelled"]


async def test_failure_drops_the_queue() -> None:
    class FailingAgent(QueueAgent):
        @override
        async def achat(self, user_input, on_persist=None):
            async for event in super().achat(user_input):
                yield event
            yield ErrorEvent(message="provider failed")

    manager = RunManager()
    agent = FailingAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    agent.release.set()
    await _wait_for_run_task(manager, state.id)

    assert state.status == "failed"
    assert len(agent.inputs) == 1
    assert [event["type"] for event in state.events] == ["text", "error"]


async def test_snapshot_lists_the_queue_until_its_turn_is_announced() -> None:
    class SlowContinuationAgent(QueueAgent):
        def __init__(self) -> None:
            super().__init__()
            self.continued = asyncio.Event()
            self.release_continuation = asyncio.Event()

        @override
        async def achat(self, user_input, on_persist=None):
            if self.inputs:
                # The provider's first event can take a while after the commit.
                self.continued.set()
                await self.release_continuation.wait()
            async for event in super().achat(user_input):
                yield event

    manager = RunManager()
    agent = SlowContinuationAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    agent.release.set()
    await asyncio.wait_for(agent.continued.wait(), 2)
    # Committed by the continuation, not yet announced: still queued for a reconnect.
    snapshot = await manager.snapshot_session("session-1")
    assert snapshot is not None
    assert snapshot["pending"]["queue"] == [_input("a", "q1")]
    assert [event["type"] for event in snapshot["pending_events"]] == ["text"]
    assert await manager.remove_queued("session-1", "q1") is None

    agent.release_continuation.set()
    await _wait_for_run_task(manager, state.id)
    assert [event["type"] for event in state.events] == ["text", "user_message", "text"]
    assert state.delivering == []


async def test_failed_commit_of_the_queued_turn_is_not_announced() -> None:
    class CommitFailingAgent(QueueAgent):
        @override
        async def achat(self, user_input, on_persist=None):
            if self.inputs:
                self.inputs.append(user_input)
                # The real achat() fails this way when persisting its user message fails.
                raise OSError("disk full")
            async for event in super().achat(user_input):
                yield event

    manager = RunManager()
    agent = CommitFailingAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    agent.release.set()
    await _wait_for_run_task(manager, state.id)

    assert state.status == "failed"
    assert len(agent.inputs) == 2
    assert [event["type"] for event in state.events] == ["text", "error"]


async def test_steer_queued_moves_the_built_message_or_leaves_it_queued() -> None:
    class ClosingAgent(QueueAgent):
        def __init__(self) -> None:
            super().__init__()
            self.accepting_steers = True

        @override
        def steer(self, message: ConversationMessage) -> bool:
            return self.accepting_steers and super().steer(message)

    manager = RunManager()
    agent = ClosingAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))
    assert await manager.enqueue(state, _input("b", "q2"))

    assert await manager.steer_queued(state, "missing") is None
    assert await manager.steer_queued(state, "q1") is True
    assert agent.steers == [_input("a", "q1")]
    assert state.queue == [_input("b", "q2")]

    agent.accepting_steers = False
    assert await manager.steer_queued(state, "q2") is False
    assert state.queue == [_input("b", "q2")]

    agent.release.set()
    await _wait_for_run_task(manager, state.id)


async def test_remove_queued_drops_only_a_pending_message() -> None:
    manager = RunManager()
    agent = QueueAgent()
    state = await _start_queue_run(manager, agent)
    assert await manager.enqueue(state, _input("a", "q1"))

    assert await manager.remove_queued("session-1", "missing") is None
    removed = await manager.remove_queued("session-1", "q1")
    assert removed is not None
    assert removed["id"] == state.id
    assert state.queue == []

    agent.release.set()
    await _wait_for_run_task(manager, state.id)
    assert len(agent.inputs) == 1


async def test_compact_run_refuses_enqueue() -> None:
    manager = RunManager()
    agent = CompactAgent()
    run = await manager.start_compact(cwd="/work", session_id="session-1", base_messages=[], agent=agent)
    state = await manager.get_run(run["id"])
    assert state is not None

    assert not await manager.enqueue(state, _input("a", "q1"))

    agent.release.set()
    await _wait_for_run_task(manager, run["id"])
    assert state.queue == []


# Background job results


def _job_block(job_id: str) -> TextBlock:
    job = {"id": job_id, "tool_use_id": "toolu_1", "name": "bash", "label": "x", "exit_code": 0}
    return text_block("done", meta={"job": job})


class JobRunAgent(SimpleAgent):
    """Chat fake with preset committed messages that can end with an error event."""

    def __init__(self, messages: list[ConversationMessage], *, error: str | None = None) -> None:
        self.messages = messages
        self.error = error

    @override
    async def achat(self, user_input, on_persist=None):
        if self.error is not None:
            yield ErrorEvent(message=self.error)
            return
        yield TextEvent(delta="reply")


def _record_deliveries(jobs: BackgroundJobs) -> list[tuple[list[TextBlock], set[str], bool]]:
    """Install a deliver callback that records the registry state at each call."""

    calls: list[tuple[list[TextBlock], set[str], bool]] = []

    async def deliver() -> None:
        calls.append((list(jobs.pending), set(jobs.in_flight), jobs.suspended))

    jobs.deliver = deliver
    return calls


async def test_run_end_drops_committed_job_results_and_redelivers_the_rest() -> None:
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
        agent=JobRunAgent([build_message("user", [committed])]),
    )
    await _wait_for_run_task(manager, run["id"])

    assert calls == [([missed], set(), False)]
    assert jobs.pending == [missed]


async def test_cancelled_run_suspends_wakes_and_still_offers_pending_results() -> None:
    manager = RunManager()
    jobs = manager.jobs_for("s1")
    calls = _record_deliveries(jobs)
    agent = BlockingAgent()
    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
        base_messages=[],
        agent=agent,
    )
    block = _job_block("job_a")
    jobs.pending.append(block)

    await manager.cancel_run(run["id"])

    assert calls == [([block], set(), True)]
    assert jobs.suspended is True


async def test_a_wake_started_as_the_run_ends_keeps_its_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job finishing between the run's final take and its finish wakes the session at once.

    The ending run must not release the results that wake took, or the next
    delivery would steer them into the wake a second time. The window is
    opened here by a finish that yields to the loop first.
    """

    manager = RunManager()
    jobs = manager.jobs_for("s1")
    block = _job_block("job_a")
    wake_agent = JobRunAgent([])
    wakes: list[dict[str, Any]] = []
    steered: list[TextBlock] = []

    async def deliver() -> None:
        if await manager.get_active_run("s1") is None:
            message = build_message("user", jobs.take_pending())
            wake_agent.messages.append(message)
            wakes.append(
                await manager.start_run(
                    cwd="/work", session_id="s1", user_message=message, base_messages=[], agent=wake_agent, wake=True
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
        user_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
        base_messages=[],
        agent=SimpleAgent(),
    )
    await _wait_for_run_task(manager, run["id"])
    [wake_run] = wakes
    wake = await _wait_for_run_task(manager, wake_run["id"])

    assert (wake.wake, wake.status, wake.user_message) == (True, "completed", build_message("user", [block]))
    assert steered == []
    assert (jobs.pending, jobs.in_flight, jobs.suspended) == ([], set(), False)


@pytest.mark.parametrize("committed", [False, True])
async def test_failed_wake_suspends_only_when_its_message_never_committed(committed: bool) -> None:
    manager = RunManager()
    jobs = manager.jobs_for("s1")
    calls = _record_deliveries(jobs)
    block = _job_block("job_a")
    jobs.pending.append(block)
    message = build_message("user", jobs.take_pending())

    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=message,
        base_messages=[],
        agent=JobRunAgent([message] if committed else [], error="provider down"),
        wake=True,
    )
    state = await _wait_for_run_task(manager, run["id"])

    assert state.status == "failed"
    if committed:
        # The result reached the session; the failure is not a reason to send it again.
        assert (jobs.pending, jobs.suspended, calls) == ([], False, [])
    else:
        assert (jobs.pending, jobs.in_flight, jobs.suspended) == ([block], set(), True)
        assert calls == [([block], set(), True)]


async def test_subscribers_see_run_start_and_finish() -> None:
    manager = RunManager()
    async with manager.subscribe() as events:
        run = await manager.start_run(
            cwd="/work",
            session_id="s1",
            user_message={"role": "user", "content": [{"type": "text", "text": "hi"}]},
            base_messages=[],
            agent=SimpleAgent(),
        )
        await _wait_for_run_task(manager, run["id"])

        started, finished = events.get_nowait(), events.get_nowait()
        assert events.empty()

    assert started == {"type": "run_started", "session_id": "s1", "run": run}
    assert finished["type"] == "run_finished"
    assert finished["session_id"] == "s1"
    assert (finished["run"]["id"], finished["run"]["status"]) == (run["id"], "completed")


async def test_live_jobs_of_an_unknown_session_is_empty_and_creates_no_registry() -> None:
    manager = RunManager()

    assert manager.live_jobs("s1") == []
    assert manager.kill_job("s1", "job_a") is False
    assert manager._jobs == {}


async def test_subscribers_see_job_start_and_finish() -> None:
    manager = RunManager()
    release = asyncio.Event()

    async def run_until_killed() -> None:
        await release.wait()

    job_task = asyncio.create_task(run_until_killed())
    job = BackgroundJob(
        id="job_a",
        tool_use_id="toolu_a",
        name="bash",
        label="sleep",
        pid=1,
        started_at="",
        task=job_task,
        kill=release.set,
    )

    async with manager.subscribe() as events:
        manager.jobs_for("s1").add(job)
        assert manager.live_jobs("s1") == [job.info()]
        assert manager.kill_job("s1", "job_a") is True
        await job_task
        await asyncio.sleep(0)

        published = [events.get_nowait() for _ in range(events.qsize())]

    assert published == [
        {"type": "job_started", "session_id": "s1", "job": job.info()},
        {"type": "job_finished", "session_id": "s1", "job": job.info()},
    ]
    assert manager.live_jobs("s1") == []


async def test_close_kills_jobs_without_waking_the_session() -> None:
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
        user_message={"role": "user", "content": [{"type": "text", "text": "go"}]},
        base_messages=[],
        agent=BlockingAgent(),
    )
    jobs.pending.append(_job_block("job_b"))

    await manager.aclose()

    # The ending run offered its pending result only with wakes already held.
    assert [suspended for _, _, suspended in calls] == [True]
    assert job_task.cancelled()
    assert jobs.pending == []


async def test_snapshot_never_lists_job_results_as_pending_input() -> None:
    manager = RunManager()
    agent = QueueAgent()
    state = await _start_queue_run(manager, agent)
    job_message = build_message("user", [_job_block("job_a")])
    assert agent.steer(_input("use sqlite", "s1"))
    assert agent.steer(job_message)
    assert await manager.enqueue(state, _input("later", "q1"))
    assert await manager.enqueue(state, build_message("user", [_job_block("job_b")]))

    snapshot = await manager.snapshot_session("session-1")

    assert snapshot is not None
    assert [message["meta"] for message in snapshot["pending"]["steers"]] == [{"input_id": "s1"}]
    assert [message["meta"] for message in snapshot["pending"]["queue"]] == [{"input_id": "q1"}]
    agent.release.set()
    await _wait_for_run_task(manager, state.id)


# Agent runs: subagent turns of the server host


CHILD_USAGE = UsageEvent(
    context_tokens=10,
    turn_usage={"input_tokens": 10, "output_tokens": 2},
    turn_cost={"total": 0.25},
    turn_duration_ms=None,
)


class ChildAgent(ChatOnlyAgent):
    """A subagent turn that commits its prompt and a priced reply; with ``release`` it waits for it first."""

    def __init__(self, release: asyncio.Event | None = None) -> None:
        self.messages: list[ConversationMessage] = []
        self.release = release
        self.calls = 0
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        if self.release is not None:
            self.release.set()

    async def _commit(self, message: ConversationMessage, on_persist) -> None:
        self.messages.append(message)
        if on_persist is not None:
            await on_persist(message)

    async def achat(self, user_input, on_persist=None):
        self.calls += 1
        await self._commit(user_input, on_persist)
        yield RetryEvent(attempt=2, max_attempts=3, delay_seconds=1.0, reason="http_status", message="overloaded")
        yield TextEvent(delta="working")
        if self.release is not None:
            await self.release.wait()
        if self.cancelled:
            yield CancelledEvent()
            return
        await self._commit(
            build_message(
                "assistant",
                [text_block("done")],
                meta={"usage": {"input_tokens": 10, "output_tokens": 2}, "cost": {"total": 0.25}},
            ),
            on_persist,
        )
        yield CHILD_USAGE


def _host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manager: RunManager) -> ServerAgentHost:
    monkeypatch.setenv("MYCODE_HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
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


async def test_child_turn_runs_as_an_agent_run_and_reports_its_outcome_before_finishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = RunManager()
    host = _host(tmp_path, monkeypatch, manager)
    child = ChildAgent()
    completed: list[tuple[ChildOutcome, RunStatus, list[str]]] = []

    async with manager.subscribe() as published:

        async def on_complete(outcome: ChildOutcome) -> None:
            state = turn.state
            assert state is not None
            published_types = [published.get_nowait()["type"] for _ in range(published.qsize())]
            completed.append((outcome, state.status, published_types))

        turn = host.start_turn(
            cast(Agent, child), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
        )
        events = [event async for event in turn.events]
        # The events end only once the turn is done, its outcome included.
        assert turn.task.done()
        finished = published.get_nowait()

    # The tap carries the SDK events the run buffered; retries are not buffered.
    assert events == [
        TextEvent(delta="working"),
        CHILD_USAGE,
    ]
    [(outcome, status_at_completion, published_before)] = completed
    assert (outcome.status, outcome.text, outcome.tool_calls, outcome.cost) == ("completed", "done", 0, {"total": 0.25})
    assert turn.outcome is outcome
    assert status_at_completion == "running"
    assert published_before == ["run_started"]

    run = finished["run"]
    assert finished == {"type": "run_finished", "session_id": "parent/toolu_1", "run": run}
    assert (run["kind"], run["session_id"], run["status"]) == ("agent", "parent/toolu_1", "completed")
    state = await manager.get_run(run["id"])
    assert state is not None
    # The child streams on its own run id, in the SSE shape, with the child's totals.
    assert [event["type"] for event in state.events] == ["text", "usage"]
    assert state.events[1]["session_cost"] == {"total": 0.25}
    assert child.messages[0] == user_text_message("find it")
    assert await manager.get_active_run("parent/toolu_1") is None
    assert manager._jobs == {}


async def test_child_turn_cancel_before_the_run_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = RunManager()
    host = _host(tmp_path, monkeypatch, manager)
    child = ChildAgent()
    outcomes: list[ChildOutcome] = []

    async def on_complete(outcome: ChildOutcome) -> None:
        outcomes.append(outcome)

    turn = host.start_turn(
        cast(Agent, child), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
    )
    turn.cancel()
    events = [event async for event in turn.events]

    assert child.calls == 0
    assert events == [CancelledEvent()]
    [outcome] = outcomes
    assert (outcome.status, outcome.error, outcome.tool_calls) == ("cancelled", "cancelled", 0)
    assert turn.state is not None
    assert turn.state.status == "cancelled"


async def test_child_turn_cancel_stops_the_running_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = RunManager()
    host = _host(tmp_path, monkeypatch, manager)
    child = ChildAgent(release=asyncio.Event())
    outcomes: list[ChildOutcome] = []

    async def on_complete(outcome: ChildOutcome) -> None:
        outcomes.append(outcome)

    turn = host.start_turn(
        cast(Agent, child), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
    )
    assert await anext(turn.events) == TextEvent(delta="working")
    turn.cancel()
    rest = [event async for event in turn.events]

    assert child.cancelled is True
    assert rest == [CancelledEvent()]
    [outcome] = outcomes
    assert (outcome.status, outcome.text) == ("cancelled", "")
    assert turn.state is not None
    assert turn.state.status == "cancelled"
    assert turn.state.cancel_requested is True


async def test_child_turn_that_cannot_start_fails_with_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = RunManager()
    host = _host(tmp_path, monkeypatch, manager)
    child = ChildAgent()
    outcomes: list[ChildOutcome] = []

    async def failing_totals(*_: object) -> None:
        raise OSError("disk gone")

    async def on_complete(outcome: ChildOutcome) -> None:
        outcomes.append(outcome)

    monkeypatch.setattr(SessionStore, "load_totals", failing_totals)
    turn = host.start_turn(
        cast(Agent, child), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
    )
    events = [event async for event in turn.events]

    assert events == []
    assert child.calls == 0
    [outcome] = outcomes
    assert (outcome.status, outcome.error) == ("failed", "disk gone")
    assert turn.outcome is outcome
    assert await manager.get_active_run("parent/toolu_1") is None


@pytest.mark.parametrize("agent", [None, "Find the loader"])
async def test_permission_request_names_the_subagent_asking(agent: str | None) -> None:
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="session-1",
        user_message=user_text_message("hi"),
        base_messages=[],
        agent=ReviewAgent(manager, "session-1", agent=agent),
    )
    request = await _wait_for_event(manager, run["id"], "permission_request")
    await manager.resolve_decision(run["id"], str(request["request_id"]), "allow")
    await _wait_for_run_task(manager, run["id"])

    assert request.get("agent") == agent
    assert ("agent" in request) is (agent is not None)


class AgentToolCallAgent(ChatOnlyAgent):
    """A turn that calls the agent tool, whose result carries the child's spend, and then another tool."""

    def cancel(self) -> None:
        return None

    async def achat(self, user_input, on_persist=None):
        del user_input
        child_spend = {"usage": {"input_tokens": 100, "output_tokens": 20}, "cost": {"total": 0.5}}
        yield ToolStartEvent(tool_call={"type": "tool_use", "id": "toolu_a", "name": "agent", "input": {}})
        yield ToolDoneEvent(tool_use_id="toolu_a", output="found", is_error=False, metadata=child_spend)
        yield ToolStartEvent(tool_call={"type": "tool_use", "id": "toolu_b", "name": "websearch", "input": {}})
        yield ToolDoneEvent(tool_use_id="toolu_b", output="x", is_error=False, metadata={"results": 3})
        yield UsageEvent(
            context_tokens=10,
            turn_usage={"input_tokens": 10, "output_tokens": 1},
            turn_cost={"total": 0.01},
            turn_duration_ms=None,
        )


async def test_agent_tool_results_add_the_child_spend_to_live_totals() -> None:
    manager = RunManager()
    run = await manager.start_run(
        cwd="/work",
        session_id="s1",
        user_message=user_text_message("hi"),
        base_messages=[],
        agent=AgentToolCallAgent(),
        session_base=_totals(1.0, usage={"input_tokens": 1000}),
    )
    state = await _wait_for_run_task(manager, run["id"])

    [usage] = [event for event in state.events if event["type"] == "usage"]
    assert usage["session_usage"] == {"input_tokens": 1110, "output_tokens": 21}
    assert usage["session_cost"] == pytest.approx({"total": 1.51})
    assert state.session_totals.cost == pytest.approx({"total": 1.51})


async def test_agent_run_holds_its_session_until_the_outcome_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = RunManager()
    host = _host(tmp_path, monkeypatch, manager)
    reached, release = asyncio.Event(), asyncio.Event()

    async def on_complete(_outcome: ChildOutcome) -> None:
        reached.set()
        await release.wait()

    turn = host.start_turn(
        cast(Agent, ChildAgent()), "find it", session_id="toolu_1", description="Find it", on_complete=on_complete
    )
    async with asyncio.timeout(5):
        await reached.wait()

    # The child turn is over, but its outcome is not saved yet: the slot stays taken.
    assert not turn.task.done()
    snapshot = await manager.snapshot_session("parent/toolu_1")
    assert snapshot is not None
    assert snapshot["run"]["status"] == "running"
    assert await manager.has_active_run("parent/toolu_1")

    release.set()
    async with asyncio.timeout(5):
        await turn.task

    assert await manager.snapshot_session("parent/toolu_1") is None
    assert not await manager.has_active_run("parent/toolu_1")
