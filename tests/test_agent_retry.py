"""Timeout and retry behavior of the provider attempt runner."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx2
import pytest

from mycode import (
    Agent,
    CancelledEvent,
    ConversationMessage,
    ErrorEvent,
    Event,
    ProviderError,
    ReasoningDoneEvent,
    ReasoningEvent,
    SessionStore,
    TextEvent,
)
from mycode.messages import build_message, text_block, thinking_block
from mycode.providers.base import (
    MessageDone,
    ProviderStreamEvent,
    StreamStarted,
    TextDelta,
    ThinkingDelta,
    ToolCallStarted,
    normalize_provider_error,
)


def _text_turn(text: str = "done") -> list[ProviderStreamEvent]:
    message: ConversationMessage = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "meta": {"usage": {"total_tokens": 10, "input_tokens": 6, "output_tokens": 4}},
    }
    return [
        TextDelta(text),
        MessageDone(message),
    ]


def _transient_error(message: str = "upstream down", **overrides: Any) -> ProviderError:
    # retry_after doubles as a fast, deterministic backoff for tests.
    overrides.setdefault("reason", "connection_error")
    overrides.setdefault("retryable", True)
    overrides.setdefault("retry_after", 0.01)
    return ProviderError(message, **overrides)


class _ScriptedAdapter:
    """Raises the scripted errors first, then streams the scripted turn."""

    def __init__(self, errors: list[ProviderError] | None = None, turn: list[ProviderStreamEvent] | None = None):
        self._errors = list(errors or [])
        self._turn = list(turn or [])
        self.attempts = 0

    async def stream_turn(self, _request: Any):
        self.attempts += 1
        if self._errors:
            raise self._errors.pop(0)
        yield StreamStarted()
        for event in self._turn:
            yield event


class _SilentFirstAdapter:
    """Hangs before the first event on attempt one, then answers normally."""

    def __init__(self, turn: list[ProviderStreamEvent]):
        self._turn = list(turn)
        self.attempts = 0

    async def stream_turn(self, _request: Any):
        self.attempts += 1
        if self.attempts == 1:
            await asyncio.sleep(60)
        yield StreamStarted()
        for event in self._turn:
            yield event


def _new_agent(tmp_path: Path, **overrides: Any) -> Agent:
    overrides.setdefault("model", "gpt-5.5")
    overrides.setdefault("session_dir", tmp_path)
    overrides.setdefault("session_id", "session")
    return Agent(**overrides)


async def _collect(agent: Agent, prompt: str = "hi") -> list[Event]:
    return [event async for event in agent.achat(prompt)]


def test_sync_operations_retry_across_event_loops(tmp_path: Path) -> None:
    agent = _new_agent(tmp_path)
    for operation in (lambda: agent.run("first"), agent.compact, lambda: agent.run("second")):
        adapter = _ScriptedAdapter(errors=[_transient_error()], turn=_text_turn())
        agent.cancel()  # Idle cancellation must not carry into the next operation.
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            operation()
        assert adapter.attempts == 2
    assert [message["role"] for message in agent.messages] == ["user", "assistant", "compact", "user", "assistant"]


async def test_transient_failures_retry_until_success(tmp_path: Path) -> None:
    adapter = _ScriptedAdapter(
        errors=[
            _transient_error("overloaded", reason="http_status", status_code=529),
            # An excessive Retry-After falls back to computed backoff.
            _transient_error("still overloaded", retry_after=120.0),
        ],
        turn=_text_turn("recovered"),
    )
    agent = _new_agent(tmp_path)
    agent.model_pricing = {"input": 1.0, "output": 2.0}
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with (
        patch("mycode.agent.get_provider_adapter", return_value=adapter),
        patch("mycode.agent.asyncio.sleep", side_effect=fake_sleep),
    ):
        events = await _collect(agent)

    retries = [event for event in events if event.type == "retry"]
    assert [(r.attempt, r.max_attempts) for r in retries] == [(2, 3), (3, 3)]
    assert retries[0].reason == "http_status"
    assert retries[0].status_code == 529
    assert retries[0].message == "overloaded"
    assert retries[0].delay_seconds == 0.01
    assert retries[1].reason == "connection_error"
    # Second backoff: 0.5s doubled once, lowered by jitter.
    assert 0.5 <= retries[1].delay_seconds <= 1.0
    assert sleeps == [0.01, pytest.approx(retries[1].delay_seconds, abs=0.001)]
    assert adapter.attempts == 3
    assert any(event.type == "text" and event.delta == "recovered" for event in events)
    assert not any(event.type == "error" for event in events)

    usage = [event for event in events if event.type == "usage"][-1]
    assert usage.turn_usage == {"total_tokens": 10, "input_tokens": 6, "output_tokens": 4}
    assert usage.turn_cost == {
        "input": 6 / 1_000_000,
        "output": 8 / 1_000_000,
        "total": 14 / 1_000_000,
    }
    assert usage.context_tokens == 10


async def test_non_retryable_failure_fails_immediately(tmp_path: Path) -> None:
    adapter = _ScriptedAdapter(errors=[ProviderError("invalid request", reason="http_status", status_code=400)])
    agent = _new_agent(tmp_path)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 1
    assert not any(event.type == "retry" for event in events)
    assert events[-1] == ErrorEvent(message="invalid request")


async def test_exhausted_retries_surface_last_error_and_persist_nothing(tmp_path: Path) -> None:
    adapter = _ScriptedAdapter(errors=[_transient_error(f"down {i}") for i in range(5)])
    agent = _new_agent(tmp_path, max_retries=2)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 3
    assert len([event for event in events if event.type == "retry"]) == 2
    assert events[-1] == ErrorEvent(message="down 2")

    # No attempt produced output — nothing but the user message is persisted.
    assert [message["role"] for message in agent.messages] == ["user"]


async def test_stream_start_timeout_cancels_and_retries(tmp_path: Path) -> None:
    adapter = _SilentFirstAdapter(_text_turn("late but fine"))
    agent = _new_agent(tmp_path, stream_start_timeout=0.05, max_retries=1)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    retries = [event for event in events if event.type == "retry"]
    assert len(retries) == 1
    assert retries[0].reason == "stream_start_timeout"
    assert adapter.attempts == 2
    assert any(event.type == "text" and event.delta == "late but fine" for event in events)


async def test_stream_start_timeout_exhausted_emits_error_event(tmp_path: Path) -> None:
    adapter = _SilentFirstAdapter(_text_turn())
    agent = _new_agent(tmp_path, stream_start_timeout=0.05, max_retries=0)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 1
    assert events[-1] == ErrorEvent(message="no provider stream event received within 0.05s")


@pytest.mark.parametrize(
    ("delta", "expected_event", "block_type"),
    [
        pytest.param(TextDelta("partial"), TextEvent(delta="partial"), "text", id="text"),
        pytest.param(ThinkingDelta("thinking"), ReasoningEvent(delta="thinking"), "thinking", id="reasoning"),
    ],
)
async def test_does_not_retry_after_streaming_output_and_persists_partial_once(
    tmp_path: Path, delta: TextDelta | ThinkingDelta, expected_event: TextEvent | ReasoningEvent, block_type: str
) -> None:
    class Adapter:
        attempts = 0

        async def stream_turn(self, _request: Any):
            self.attempts += 1
            yield StreamStarted()
            yield delta
            raise _transient_error("stream died mid-turn")

    adapter = Adapter()
    agent = _new_agent(tmp_path)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 1
    assert not any(event.type == "retry" for event in events)
    assert events[0] == expected_event
    assert events[-1] == ErrorEvent(message="stream died mid-turn")

    messages = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
    assert messages == agent.messages
    assert [message["role"] for message in messages] == ["user", "assistant"]
    assistant = messages[-1]
    [partial] = assistant["content"]
    assert (partial["type"], partial.get("text")) == (block_type, expected_event.delta)
    assert [event.duration_ms for event in events if isinstance(event, ReasoningDoneEvent)] == (
        [partial["meta"]["duration_ms"]] if block_type == "thinking" else []
    )
    assert assistant["meta"]["stop_reason"] == "error"
    assert assistant["meta"]["error"] == "stream died mid-turn"


async def test_cancel_interrupts_backoff_and_honors_retry_after(tmp_path: Path) -> None:
    adapter = _ScriptedAdapter(
        errors=[_transient_error("rate limited", reason="http_status", status_code=429, retry_after=30.0)],
        turn=_text_turn(),
    )
    agent = _new_agent(tmp_path)
    events: list[Event] = []

    async def run() -> None:
        async for event in agent.achat("hi"):
            events.append(event)
            if event.type == "retry":
                agent.cancel()

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        # Fails within the timeout only if cancel() does not interrupt the
        # 30s Retry-After backoff.
        await asyncio.wait_for(run(), timeout=5)

    retries = [event for event in events if event.type == "retry"]
    assert retries[0].delay_seconds == 30.0
    assert adapter.attempts == 1
    assert events[-1] == CancelledEvent()


class _FailingCleanupAdapter:
    def __init__(self, error: Exception):
        self._error = error
        self.attempts = 0

    async def stream_turn(self, _request: Any):
        self.attempts += 1
        try:
            yield TextDelta("partial")
            await asyncio.Event().wait()
        finally:
            raise self._error


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("close failed"), id="oserror"),
        pytest.param(ProviderError("close failed", retryable=True), id="provider-error"),
    ],
)
async def test_provider_cleanup_failure_emits_error_on_cancel(tmp_path: Path, error: Exception) -> None:
    agent = _new_agent(tmp_path)
    adapter = _FailingCleanupAdapter(error)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        stream = agent.achat("go")
        assert (await anext(stream)).type == "text"
        agent.cancel()
        events = [event async for event in stream]

    assert events == [ErrorEvent(message="close failed")]
    assert adapter.attempts == 1


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(OSError("close failed"), id="oserror"),
        pytest.param(ProviderError("close failed", retryable=True), id="provider-error"),
    ],
)
async def test_provider_cleanup_failure_propagates_on_aclose(tmp_path: Path, error: Exception) -> None:
    agent = _new_agent(tmp_path)
    adapter = _FailingCleanupAdapter(error)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        stream = agent.achat("go")
        assert (await anext(stream)).type == "text"
        with pytest.raises(type(error), match="close failed"):
            await stream.aclose()

    assert adapter.attempts == 1


async def test_failure_after_stream_start_but_before_output_still_retries(tmp_path: Path) -> None:
    class _DiesMidHandshakeAdapter:
        """Stream starts (e.g. mid tool-call arguments) but dies before output."""

        def __init__(self, turn: list[ProviderStreamEvent]):
            self._turn = list(turn)
            self.attempts = 0

        async def stream_turn(self, _request: Any):
            self.attempts += 1
            yield StreamStarted()
            if self.attempts == 1:
                raise _transient_error("died before any output")
            for event in self._turn:
                yield event

    adapter = _DiesMidHandshakeAdapter(_text_turn("second try"))
    agent = _new_agent(tmp_path)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 2
    assert len([event for event in events if event.type == "retry"]) == 1
    assert any(event.type == "text" and event.delta == "second try" for event in events)


@pytest.mark.parametrize("tool_call_started", [False, True])
async def test_thinking_without_text_still_retries_and_is_timed_from_the_new_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_call_started: bool
) -> None:
    now = 0.0
    monkeypatch.setattr("mycode.agent.time", SimpleNamespace(monotonic=lambda: now))

    class Adapter:
        attempts = 0

        async def stream_turn(self, _request: Any):
            nonlocal now
            self.attempts += 1
            yield StreamStarted()
            yield ThinkingDelta("")
            if self.attempts == 1:
                now += 60
                if tool_call_started:
                    yield ToolCallStarted()
                raise _transient_error("died before any text")
            now += 2
            message = build_message("assistant", [thinking_block(""), text_block("second try")])
            yield MessageDone(message)

    adapter = Adapter()
    agent = _new_agent(tmp_path)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = await _collect(agent)

    assert adapter.attempts == 2
    assert [event for event in events if isinstance(event, ReasoningDoneEvent)] == [
        *([ReasoningDoneEvent(duration_ms=60_000)] if tool_call_started else []),
        ReasoningDoneEvent(duration_ms=2000),
    ]
    assert agent.messages[-1]["content"] == [
        thinking_block("", meta={"duration_ms": 2000}),
        text_block("second try"),
    ]


async def test_cancel_before_any_thinking_text_persists_the_stopped_response(tmp_path: Path) -> None:
    class Adapter:
        async def stream_turn(self, _request: Any):
            yield ThinkingDelta("")
            await asyncio.Event().wait()

    agent = _new_agent(tmp_path)

    with patch("mycode.agent.get_provider_adapter", return_value=Adapter()):
        stream = agent.achat("hi")
        assert await anext(stream) == ReasoningEvent(delta="")
        agent.cancel()
        assert [event.type async for event in stream] == ["reasoning_done", "cancelled"]

    messages = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
    assert [message["role"] for message in messages] == ["user", "assistant"]
    [thinking] = messages[-1]["content"]
    assert thinking["type"] == "thinking"
    assert "duration_ms" in thinking["meta"]
    assert messages[-1]["meta"]["stop_reason"] == "cancelled"


async def test_acompact_retries_and_keeps_successful_marker_usage(tmp_path: Path) -> None:
    class _FlakySummaryAdapter:
        def __init__(self):
            self.attempts = 0

        async def stream_turn(self, _request: Any):
            self.attempts += 1
            if self.attempts == 2:  # request 1 is the chat turn, 2+ the summary
                raise _transient_error("summary attempt lost")
            yield StreamStarted()
            text = "chat reply" if self.attempts == 1 else "THE_SUMMARY"
            message: ConversationMessage = {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
                "meta": {"usage": {"total_tokens": 42}},
            }
            yield MessageDone(message)

    adapter = _FlakySummaryAdapter()
    agent = _new_agent(tmp_path, compact_threshold=0)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        async for _ in agent.achat("hello"):
            pass
        marker = await agent.acompact()

    assert adapter.attempts == 3
    summary = marker["content"][0]
    assert summary["type"] == "text"
    assert summary["text"] == "THE_SUMMARY"
    assert marker["meta"]["usage"] == {"total_tokens": 42}


def test_normalized_provider_errors_are_readable_and_classified() -> None:
    # str(httpx2.ReadTimeout("")) is empty; the incident surfaced it as a blank error.
    error = normalize_provider_error(httpx2.ReadTimeout(""), "openai")
    assert error.retryable
    assert error.reason == "request_timeout"
    assert str(error) == "ReadTimeout while streaming from openai"

    class _FakeStatusError(Exception):
        """Duck-typed shape shared by openai/anthropic APIStatusError."""

        def __init__(self) -> None:
            super().__init__("rate limited")
            self.status_code = 429
            self.response = httpx2.Response(429, headers={"retry-after": "7"})

    error = normalize_provider_error(_FakeStatusError(), "openai")
    assert error.retryable
    assert error.reason == "http_status"
    assert error.status_code == 429
    assert error.retry_after == 7.0
