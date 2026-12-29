"""Tests for Agent construction, execution, persistence, and cancellation."""

import asyncio
import json
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import mycode.models
from mycode import (
    Agent,
    CancelledEvent,
    ContentBlock,
    ConversationMessage,
    ErrorEvent,
    Event,
    Hooks,
    ReasoningDoneEvent,
    ReasoningEvent,
    RunResult,
    SessionStore,
    TextEvent,
    ToolContext,
    ToolDoneEvent,
    ToolExecutionResult,
    ToolHookContext,
    ToolOutputEvent,
    ToolSpec,
    ToolStartEvent,
    UsageEvent,
    build_message,
    text_block,
    tool,
)
from mycode.messages import MessageMeta, ToolUseBlock, flatten_message_text, tool_result_block, tool_use_block
from mycode.models import load_models_catalog
from mycode.providers.base import MessageDone, ProviderStreamEvent, TextDelta, ThinkingDelta, ToolCallStarted


class _FakeProviderAdapter:
    def __init__(self, turns: list[list[ProviderStreamEvent]]):
        self._turns = list(turns)
        self.requests = []
        self.message_snapshots = []

    async def stream_turn(self, request):
        self.requests.append(request)
        self.message_snapshots.append(deepcopy(request.messages))
        events = self._turns.pop(0) if self._turns else []
        for event in events:
            yield event


def _ping_runner(_ctx: ToolContext[None], args: dict[str, object]) -> ToolExecutionResult:
    text = str(args.get("text") or "")
    return ToolExecutionResult(output=f"pong: {text}")


_PING_TOOL = ToolSpec(
    name="ping",
    description="Echoes a short string.",
    input_schema={
        "type": "object",
        "properties": {"text": {"type": "string", "description": "Text to echo."}},
        "required": ["text"],
        "additionalProperties": False,
    },
    runner=_ping_runner,
)


@tool
def note() -> str:
    """Return a fixed note."""

    return "hello from sdk"


def _assistant_turn(*blocks: ContentBlock, meta: MessageMeta | None = None) -> list[ProviderStreamEvent]:
    message_meta: MessageMeta = {**(meta or {})}
    if any(block["type"] == "tool_use" for block in blocks):
        message_meta.setdefault("stop_reason", "tool_use")
    return [MessageDone(build_message("assistant", blocks, meta=message_meta))]


def _text_turn(text: str = "done", *, meta: MessageMeta | None = None) -> list[ProviderStreamEvent]:
    return _assistant_turn({"type": "text", "text": text}, meta=meta)


def _tool_turn(
    name: str,
    tool_input: dict[str, object] | None = None,
    *,
    call_id: str = "call-1",
    meta: MessageMeta | None = None,
) -> list[ProviderStreamEvent]:
    return _assistant_turn(
        {"type": "tool_use", "id": call_id, "name": name, "input": {} if tool_input is None else tool_input},
        meta=meta,
    )


def _chat_events(events: list[Event]) -> list[Event]:
    """Drop the per-request usage events; usage flows have dedicated tests."""

    return [event for event in events if event.type != "usage"]


async def _collect_events(stream: AsyncIterator[Event]) -> list[Event]:
    return [event async for event in stream]


def _new_agent(tmp_path: Path, **overrides: Any) -> Agent:
    overrides.setdefault("model", "gpt-5.5")
    overrides.setdefault("session_dir", tmp_path)
    overrides.setdefault("session_id", "session")
    return Agent(**overrides)


# ---------------------------------------------------------------------------
# Configuration, requests, and turn control
# ---------------------------------------------------------------------------


def test_agent_forwards_runtime_configuration_to_provider(tmp_path: Path) -> None:
    default_adapter = _FakeProviderAdapter([_text_turn()])
    with patch("mycode.agent.get_provider_adapter", return_value=default_adapter):
        _new_agent(tmp_path).run("hello")

    configured_adapter = _FakeProviderAdapter([_text_turn()])
    configured_agent = _new_agent(
        tmp_path,
        session_id="configured-session",
        system="Use this exact system prompt.",
        reasoning_effort="vendor-specific",
        tools=[_PING_TOOL, note],
    )
    with patch("mycode.agent.get_provider_adapter", return_value=configured_adapter):
        configured_agent.run("hello")

    assert default_adapter.requests[0].tools == []
    request = configured_adapter.requests[0]
    assert request.session_id == "configured-session"
    assert request.system == "Use this exact system prompt."
    assert request.reasoning_effort == "vendor-specific"
    # Definitions keep the order the tools were given in.
    assert [tool_definition["name"] for tool_definition in request.tools] == ["ping", "note"]


async def test_current_date_notice_leads_each_user_message_on_a_later_local_date() -> None:
    def stamp(day: int, hour: int, minute: int = 0) -> MessageMeta:
        """A commit stamp for a local time on a day of March 2026, in UTC as the agent writes it."""

        return {"created_at": datetime(2026, 3, day, hour, minute).astimezone(UTC).isoformat()}

    def notice(day: int) -> ContentBlock:
        return text_block(f"<current_date>2026-03-0{day}</current_date>")

    call = tool_use_block(tool_id="call_1", name="ping", input={"text": "x"})
    result = tool_result_block(tool_use_id="call_1", output="pong: x")
    agent = Agent(
        model="gpt-5.5",
        include_current_date=True,
        messages=[
            # A message without a stamp has no date to report.
            build_message("user", [text_block("unstamped")]),
            build_message("assistant", [text_block("ok")]),
            build_message("user", [text_block("start")], meta=stamp(2, 9)),
            build_message("assistant", [text_block("hi")]),
            build_message("user", [text_block("run it")], meta=stamp(2, 23, 55)),
            build_message("assistant", [call]),
            # Midnight passes while the tool runs. Tool results carry no notice.
            build_message("user", [result], meta=stamp(3, 0, 5)),
            build_message("assistant", [text_block("ran")]),
        ],
    )
    adapter = _FakeProviderAdapter([_text_turn("one"), _text_turn("two")])
    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        await _collect_events(agent.achat(build_message("user", [text_block("next")], meta=stamp(3, 0, 30))))
        await _collect_events(agent.achat(build_message("user", [text_block("more")], meta=stamp(3, 9))))

    first, second = adapter.message_snapshots
    assert [message["content"] for message in first] == [
        [text_block("unstamped")],
        [text_block("ok")],
        [notice(2), text_block("start")],
        [text_block("hi")],
        [text_block("run it")],
        [call],
        [result],
        [text_block("ran")],
        [notice(3), text_block("next")],
    ]
    # The next request repeats the notices in place and adds none for the same date.
    assert second[: len(first)] == first
    assert [message["content"] for message in second[len(first) :]] == [[text_block("one")], [text_block("more")]]
    # The notices exist only in requests.
    assert agent.messages[8]["content"] == [text_block("next")]


def test_set_model_replaces_model_settings_and_keeps_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    catalog_path = tmp_path / "models_catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "models": {
                    "gemini-2.5-flash": {
                        "context_window": 1_000_000,
                        "max_output_tokens": 65_536,
                        "supports_image_input": True,
                        "supports_pdf_input": True,
                        "cost": {"input": 0.3, "output": 2.5},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(mycode.models, "_MODELS_CATALOG_PATH", catalog_path)
            load_models_catalog.cache_clear()
            agent = _new_agent(
                tmp_path,
                provider="openai",
                api_key="key",
                api_base="https://proxy.example/v1",
                reasoning_effort="high",
                legacy_max_tokens=True,
                max_tokens=1000,
                context_window=5000,
                supports_image_input=False,
                supports_pdf_input=False,
                system="Keep me.",
            )
            with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([_text_turn("first")])):
                agent.run("hello")

            # Omitted arguments reset to their defaults instead of carrying over.
            agent.set_model("gemini-2.5-flash")
            adapter = _FakeProviderAdapter([_text_turn("second")])
            with patch("mycode.agent.get_provider_adapter", return_value=adapter):
                agent.run("again")

            request = adapter.requests[0]
            assert (request.provider, request.model, request.system) == ("google", "gemini-2.5-flash", "Keep me.")
            assert (request.api_key, request.api_base, request.reasoning_effort) == (None, None, None)
            assert request.legacy_max_tokens is False
            assert request.max_tokens == 65_536
            assert request.supports_image_input is True
            assert request.supports_pdf_input is True
            assert agent.context_window == 1_000_000
            assert agent.model_pricing == {"input": 0.3, "output": 2.5}
            assert [flatten_message_text(message) for message in adapter.message_snapshots[0]] == [
                "hello",
                "first",
                "again",
            ]

            with pytest.raises(ValueError, match="could not infer provider"):
                agent.set_model("not-a-real-model")
            assert (agent.provider, agent.model, agent.context_window) == (
                "google",
                "gemini-2.5-flash",
                1_000_000,
            )
    finally:
        load_models_catalog.cache_clear()


def test_agent_run_collects_stream_events(tmp_path: Path) -> None:
    adapter = _FakeProviderAdapter(
        [
            [
                ThinkingDelta("plan "),
                TextDelta("hello"),
                *_assistant_turn(
                    {"type": "thinking", "text": "plan "},
                    {"type": "text", "text": "hello"},
                ),
            ]
        ]
    )

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        result = _new_agent(tmp_path).run("hi")

    assert result.text == "hello"
    assert result.error is None
    events = _chat_events(result.events)
    assert [event.type for event in events] == ["reasoning", "reasoning_done", "text"]
    assert events[0] == ReasoningEvent(delta="plan ")
    assert isinstance(events[1], ReasoningDoneEvent)
    assert isinstance(events[1].duration_ms, int)
    assert events[2] == TextEvent(delta="hello")


def test_agent_run_rejects_non_user_messages(tmp_path: Path) -> None:
    adapter = _FakeProviderAdapter([_text_turn()])
    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        result = _new_agent(tmp_path).run({"role": "assistant", "content": [text_block("bad")]})

    assert result.text == ""
    assert result.error == "user input must be a user message"
    assert [event.type for event in result.events] == ["error"]
    assert adapter.requests == []


@pytest.mark.parametrize(
    ("tool_calls", "assistant_meta", "expected_output"),
    [
        pytest.param(
            [
                {"type": "tool_use", "id": "call-1", "name": "optional_tool", "input": {"value": "one"}},
                {"type": "tool_use", "id": "call-2", "name": "optional_tool", "input": {"value": "two"}},
            ],
            {"stop_reason": "length"},
            "error: tool call was truncated by the output token limit and was not executed",
            id="truncated",
        ),
        pytest.param(
            [
                {
                    "type": "tool_use",
                    "id": "call-1",
                    "name": "optional_tool",
                    "input": {},
                    "meta": {
                        "invalid_input": True,
                        "raw_arguments": '{"value":oops}',
                        "parse_error": "Expecting value: line 1 column 10 (char 9)",
                    },
                }
            ],
            {"stop_reason": "tool_use"},
            "\n".join(
                [
                    "error: invalid arguments for optional_tool and the call was not executed.",
                    "parse error: Expecting value: line 1 column 10 (char 9)",
                    'raw arguments: {"value":oops}',
                ]
            ),
            id="invalid-input",
        ),
        pytest.param(
            [{"type": "tool_use", "id": "call-1", "name": "read", "input": {"path": "test.txt"}}],
            {"stop_reason": "tool_use"},
            "error: unknown tool: read",
            id="unknown-tool",
        ),
    ],
)
async def test_invalid_tool_calls_are_reported_without_execution(
    tmp_path: Path,
    tool_calls: list[ToolUseBlock],
    assistant_meta: MessageMeta,
    expected_output: str,
) -> None:
    calls: list[str] = []

    @tool
    def optional_tool(value: str = "default") -> str:
        """Record one optional tool call."""

        calls.append(value)
        return value

    adapter = _FakeProviderAdapter([_assistant_turn(*tool_calls, meta=assistant_meta), _text_turn("recovered")])
    agent = _new_agent(tmp_path, tools=[optional_tool])

    persisted: list[ConversationMessage] = []

    async def on_persist(message: ConversationMessage) -> None:
        persisted.append(message)

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = _chat_events(await _collect_events(agent.achat("run the tool", on_persist=on_persist)))

    assert calls == []
    expected_ids = [call["id"] for call in tool_calls]
    expected_results = [
        {"type": "tool_result", "tool_use_id": call_id, "output": expected_output, "is_error": True}
        for call_id in expected_ids
    ]
    assert [event for event in events if isinstance(event, ToolStartEvent)] == [
        ToolStartEvent(tool_call=call) for call in tool_calls
    ]
    assert [event for event in events if isinstance(event, ToolDoneEvent)] == [
        ToolDoneEvent(tool_use_id=call_id, output=expected_output, is_error=True) for call_id in expected_ids
    ]
    assert adapter.message_snapshots[1][-1]["content"] == expected_results
    assert [message["role"] for message in agent.messages] == ["user", "assistant", "user", "assistant"]
    assert agent.messages[-1]["content"] == [{"type": "text", "text": "recovered"}]
    assert persisted == agent.messages
    assert SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id) == agent.messages


@pytest.mark.parametrize(
    ("meta", "error"),
    [
        ({"stop_reason": "error"}, "provider returned an error response"),
        ({"stop_reason": "error", "error": "blocked by policy"}, "blocked by policy"),
    ],
)
async def test_provider_error_message_ends_turn_without_executing_tools(
    tmp_path: Path, meta: MessageMeta, error: str
) -> None:
    calls: list[str] = []

    @tool
    def optional_tool(value: str = "default") -> str:
        """Record a value."""

        calls.append(value)
        return value

    adapter = _FakeProviderAdapter([_tool_turn("optional_tool", meta=meta)])
    agent = _new_agent(tmp_path, tools=[optional_tool])

    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        events = _chat_events(await _collect_events(agent.achat("run the tool")))

    assert events == [ErrorEvent(message=error)]
    assert agent.messages[-1]["meta"]["error"] == error
    assert calls == []
    assert len(adapter.message_snapshots) == 1


class TestAgentTurnLimits:
    async def test_achat_has_no_default_turn_limit(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        call_ids = [f"call-{idx}" for idx in range(1, 22)]
        adapter = _FakeProviderAdapter(
            [_tool_turn("ping", {"text": "hello"}, call_id=call_id) for call_id in call_ids]
            + [[TextDelta("All done."), *_text_turn("All done.")]]
        )

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = _chat_events(await _collect_events(agent.achat("hello")))

        assert [event for event in events if isinstance(event, ToolDoneEvent)] == [
            ToolDoneEvent(tool_use_id=call_id, output="pong: hello", is_error=False) for call_id in call_ids
        ]
        assert events[-1] == TextEvent(delta="All done.")
        assert agent.messages[-1]["role"] == "assistant"
        assert agent.messages[-1]["content"] == [text_block("All done.")]

    async def test_achat_respects_explicit_turn_limit(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path, max_turns=2, tools=[_PING_TOOL])
        adapter = _FakeProviderAdapter(
            [
                _tool_turn("ping", {"text": "1"}, call_id="call-1"),
                _tool_turn("ping", {"text": "2"}, call_id="call-2"),
            ]
        )

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = _chat_events(await _collect_events(agent.achat("hello")))

        assert events[-1] == ErrorEvent(message="max_turns reached")


# ---------------------------------------------------------------------------
# Sessions and persistence
# ---------------------------------------------------------------------------


class TestAgentSessions:
    @pytest.mark.parametrize(
        ("failed_role", "expected_roles", "expected_requests"),
        [
            pytest.param("user", [], 0, id="user"),
            pytest.param("assistant", ["user"], 1, id="assistant"),
        ],
    )
    async def test_failed_commit_does_not_publish_the_message(
        self,
        tmp_path: Path,
        failed_role: str,
        expected_roles: list[str],
        expected_requests: int,
    ) -> None:
        agent = _new_agent(tmp_path)
        adapter = _FakeProviderAdapter([_text_turn()])
        failure = OSError("custom persistence failed")

        async def persist(message: ConversationMessage) -> None:
            assert datetime.fromisoformat(message["meta"]["created_at"]).utcoffset() == timedelta(0)
            assert message not in agent.messages
            if message["role"] == failed_role:
                raise failure

        with (
            patch("mycode.agent.get_provider_adapter", return_value=adapter),
            pytest.raises(OSError, match="custom persistence failed") as exc,
        ):
            await _collect_events(agent.achat("hello", on_persist=persist))

        assert exc.value is failure
        assert [message["role"] for message in agent.messages] == expected_roles
        assert await SessionStore(data_dir=tmp_path).load_raw_messages(agent.session_id) == agent.messages
        assert len(adapter.requests) == expected_requests

    async def test_achat_resumes_existing_session_history(self, tmp_path: Path) -> None:
        first = _new_agent(tmp_path, session_id="s2")
        with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([_text_turn("first reply")])):
            await _collect_events(first.achat("first question"))

        second = _new_agent(tmp_path, session_id="s2")
        adapter = _FakeProviderAdapter([_text_turn("second reply")])

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            await _collect_events(second.achat("second question"))

        assert [message["content"][0]["text"] for message in adapter.message_snapshots[0]] == [
            "first question",
            "first reply",
            "second question",
        ]

    async def test_rejects_explicit_messages_for_existing_sessions(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path, session_id="s3")
        with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([_text_turn()])):
            await _collect_events(agent.achat("hi"))

        with pytest.raises(ValueError, match="already exists"):
            _new_agent(tmp_path, session_id="s3", messages=[])

        with pytest.raises(ValueError, match="already exists"):
            _new_agent(
                tmp_path,
                session_id="s3",
                messages=[{"role": "user", "content": [text_block("fake history")]}],
            )

    async def test_achat_persists_reasoning_blocks(self, tmp_path: Path) -> None:
        persisted: list[ConversationMessage] = []
        agent = _new_agent(tmp_path)

        async def on_persist(message: ConversationMessage) -> None:
            persisted.append(message)

        adapter = _FakeProviderAdapter(
            [
                [
                    ThinkingDelta("hidden "),
                    TextDelta("Visible answer"),
                    *_assistant_turn(
                        {"type": "thinking", "text": "hidden "},
                        {"type": "text", "text": "Visible answer"},
                    ),
                ]
            ]
        )

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = _chat_events(await _collect_events(agent.achat("hello", on_persist=on_persist)))

        assert [event.type for event in events] == ["reasoning", "reasoning_done", "text"]
        assert events[0] == ReasoningEvent(delta="hidden ")
        assert isinstance(events[1], ReasoningDoneEvent)
        duration_ms = events[1].duration_ms
        assert isinstance(duration_ms, int)
        assert events[2] == TextEvent(delta="Visible answer")
        assistant_messages = [m for m in persisted if m.get("role") == "assistant"]
        assert assistant_messages[0]["content"] == [
            {"type": "thinking", "text": "hidden ", "meta": {"duration_ms": duration_ms}},
            {"type": "text", "text": "Visible answer"},
        ]

    async def test_achat_times_thinking_without_the_text_or_tool_arguments_after_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 0.0
        monkeypatch.setattr("mycode.agent.time", SimpleNamespace(monotonic=lambda: now))

        class Adapter:
            requests = 0

            async def stream_turn(self, _request: Any) -> AsyncIterator[ProviderStreamEvent]:
                nonlocal now
                self.requests += 1
                if self.requests == 2:
                    yield _text_turn()[0]
                    return
                yield ThinkingDelta("plan")
                now += 2
                yield TextDelta("Let me check.")
                now += 10
                # Two blocks in a row are one stretch of thinking.
                yield ThinkingDelta("which file")
                now += 1
                yield ThinkingDelta("")
                now += 3
                yield ToolCallStarted()
                now += 30
                yield _assistant_turn(
                    {"type": "thinking", "text": "plan"},
                    {"type": "text", "text": "Let me check."},
                    {"type": "thinking", "text": "which file"},
                    {"type": "thinking", "text": ""},
                    {"type": "tool_use", "id": "call-1", "name": "ping", "input": {"text": "hi"}},
                )[0]

        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        with patch("mycode.agent.get_provider_adapter", return_value=Adapter()):
            events = _chat_events(await _collect_events(agent.achat("hello")))

        assert events[:6] == [
            ReasoningEvent(delta="plan"),
            ReasoningDoneEvent(duration_ms=2000),
            TextEvent(delta="Let me check."),
            ReasoningEvent(delta="which file"),
            ReasoningEvent(delta=""),
            ReasoningDoneEvent(duration_ms=4000),
        ]
        assert agent.messages[1]["content"][:4] == [
            {"type": "thinking", "text": "plan", "meta": {"duration_ms": 2000}},
            {"type": "text", "text": "Let me check."},
            {"type": "thinking", "text": "which file"},
            {"type": "thinking", "text": "", "meta": {"duration_ms": 4000}},
        ]


# ---------------------------------------------------------------------------
# Streaming tool output
# ---------------------------------------------------------------------------


class TestCustomTools:
    async def test_live_output_marks_an_omitted_middle_segment(self, tmp_path: Path) -> None:
        release = asyncio.Event()
        emitted = asyncio.Event()

        @tool(streams_output=True)
        async def burst(ctx: ToolContext[None]) -> str:
            """Emit more text than the live buffer can retain."""

            assert ctx.emit is not None
            ctx.emit("partial")
            await release.wait()
            ctx.emit("x" * (60 * 1024))
            ctx.emit("\ntail\n")
            emitted.set()
            return "complete"

        agent = _new_agent(tmp_path, tools=[burst])
        adapter = _FakeProviderAdapter([_tool_turn("burst"), _text_turn()])

        events: list[Event] = []
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                async for event in agent.achat("run tool"):
                    events.append(event)
                    if event.type == "tool_output" and event.output == "partial":
                        release.set()
                        await emitted.wait()

        events = _chat_events(events)
        displayed = "".join(event.output for event in events if event.type == "tool_output")
        assert displayed.startswith("partial\n[live output omitted]\n")
        assert displayed.endswith("\ntail\n")
        assert displayed.count("[live output omitted]") == 1
        assert isinstance(events[-1], ToolDoneEvent)
        assert events[-1].output == "complete"

    async def test_metadata_alone_reaches_the_consumer_while_the_tool_runs(self, tmp_path: Path) -> None:
        release = asyncio.Event()

        @tool(streams_output=True)
        async def announce(ctx: ToolContext[None]) -> str:
            """Name what the call works on, then wait."""

            assert ctx.emit is not None
            ctx.emit(metadata={"child": "a"})
            await release.wait()
            return "complete"

        agent = _new_agent(tmp_path, tools=[announce])
        adapter = _FakeProviderAdapter([_tool_turn("announce"), _text_turn()])

        events: list[Event] = []
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(5):
                async for event in agent.achat("run tool"):
                    events.append(event)
                    if event.type == "tool_output":
                        release.set()

        events = _chat_events(events)
        assert [event.type for event in events[:3]] == ["tool_start", "tool_output", "tool_done"]
        assert events[1] == ToolOutputEvent(tool_use_id="call-1", output="", metadata={"child": "a"})

    async def test_unread_metadata_is_replaced_and_survives_trimmed_text(self, tmp_path: Path) -> None:
        @tool(streams_output=True)
        async def burst(ctx: ToolContext[None]) -> str:
            """Set metadata twice and overflow the live text before the consumer reads."""

            assert ctx.emit is not None
            ctx.emit(metadata={"phase": "setup"})
            ctx.emit("head\n", metadata={"child": "a"})
            ctx.emit("x" * (60 * 1024))
            ctx.emit("\ntail\n")
            return "complete"

        agent = _new_agent(tmp_path, tools=[burst])
        adapter = _FakeProviderAdapter([_tool_turn("burst"), _text_turn()])

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = _chat_events(await _collect_events(agent.achat("run tool")))

        [output] = [event for event in events if isinstance(event, ToolOutputEvent)]
        assert output.metadata == {"child": "a"}
        assert output.output.startswith("[live output omitted]\nxxx")
        assert output.output.endswith("\ntail\n")


# ---------------------------------------------------------------------------
# Nested calls in the agent loop
# ---------------------------------------------------------------------------


async def _chat(agent: Agent, *calls: tuple[str, dict[str, object]]) -> list[Event]:
    """Answer with one tool call per turn, ids ``call_1`` on, then with text; return the events but usage."""

    turns = [_tool_turn(name, tool_input, call_id=f"call_{index}") for index, (name, tool_input) in enumerate(calls, 1)]
    with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([*turns, _text_turn()])):
        return _chat_events(await _collect_events(agent.achat("go")))


def _done(events: list[Event], tool_use_id: str = "call_1") -> ToolDoneEvent:
    return next(event for event in events if isinstance(event, ToolDoneEvent) and event.tool_use_id == tool_use_id)


async def test_custom_tools_can_call_and_stream_other_tools(tmp_path: Path) -> None:
    @tool(streams_output=True)
    async def read_back_async(context: ToolContext[None]) -> str:
        """Fetch the note through another tool, streaming the output."""

        output = (await context.acall(note, {})).output
        if context.emit:
            context.emit(output)
        return output

    agent = _new_agent(tmp_path, tools=[note, read_back_async])
    events = await _chat(agent, ("read_back_async", {}))

    # The nested call has its own events, which name the call that made it.
    assert [(event.type, getattr(event, "parent_tool_use_id", None)) for event in events] == [
        ("tool_start", None),
        ("tool_start", "call_1"),
        ("tool_done", "call_1"),
        ("tool_output", None),
        ("tool_done", None),
    ]
    nested_start, nested_done, output, done = events[1:]
    assert isinstance(nested_start, ToolStartEvent)
    assert nested_start.tool_call["id"] == "call_1/1"
    assert nested_start.tool_call["name"] == "note"
    assert isinstance(nested_done, ToolDoneEvent)
    assert (nested_done.tool_use_id, nested_done.output) == ("call_1/1", "hello from sdk")
    assert isinstance(output, ToolOutputEvent)
    assert output.output == "hello from sdk"
    assert isinstance(done, ToolDoneEvent)
    assert done.output == "hello from sdk"
    # Only the model's own call is part of the conversation.
    results = [block for message in agent.messages for block in message["content"] if block["type"] == "tool_result"]
    assert [block["tool_use_id"] for block in results] == ["call_1"]


async def test_nested_calls_pass_hooks_with_their_parent(tmp_path: Path) -> None:
    seen: list[tuple[str, str, str | None]] = []
    hooks = Hooks()

    @tool
    def load(name: str) -> str:
        """Load a note."""
        return f"note {name}"

    @tool
    async def twice(ctx: ToolContext[None], name: str) -> str:
        """Load a note twice through nested calls."""
        first = await ctx.acall(load, {"name": name})
        second = await ctx.acall(load, {"name": name})
        return f"{first.output} / {second.output}"

    @hooks.before_tool
    def deny_second(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
        seen.append((ctx.tool_call_id, ctx.tool_name, ctx.parent.tool_name if ctx.parent else None))
        if ctx.tool_call_id == "call_1/2":
            return ToolExecutionResult(output="error: not this one", is_error=True)
        return None

    # load is not one of the agent's tools: a nested call runs the tool it is given.
    events = await _chat(_new_agent(tmp_path, tools=[twice], hooks=hooks), ("twice", {"name": "a"}))

    assert seen == [("call_1", "twice", None), ("call_1/1", "load", "twice"), ("call_1/2", "load", "twice")]
    assert _done(events).output == "note a / error: not this one"
    assert _done(events, "call_1/2").is_error


async def test_nested_calls_overlap_only_when_parallel_safe(tmp_path: Path) -> None:
    running = 0
    peaks: dict[str, int] = {}
    all_shared = asyncio.Event()

    async def track(name: str) -> str:
        nonlocal running
        running += 1
        peaks[name] = max(peaks.get(name, 0), running)
        if name == "shared":
            if running == 3:
                all_shared.set()
            await all_shared.wait()
        else:
            await asyncio.sleep(0)
        running -= 1
        return name

    @tool(parallel_safe=True)
    async def shared() -> str:
        """Overlaps with other shared calls."""
        return await track("shared")

    @tool
    async def alone() -> str:
        """Runs by itself."""
        return await track("alone")

    @tool
    async def fan_out(ctx: ToolContext[None], name: str) -> str:
        """Make three nested calls at once."""
        target = {"shared": shared, "alone": alone}[name]
        await asyncio.gather(*(ctx.acall(target, {}) for _ in range(3)))
        return "ok"

    agent = _new_agent(tmp_path, tools=[shared, alone, fan_out])
    async with asyncio.timeout(2):
        await _chat(agent, ("fan_out", {"name": "shared"}), ("fan_out", {"name": "alone"}))

    assert peaks == {"shared": 3, "alone": 1}


async def test_cancel_ends_nested_calls_with_their_own_events(tmp_path: Path) -> None:
    started = asyncio.Event()

    @tool
    async def wait_forever() -> str:
        """Never returns."""
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Wait for a nested call."""
        return (await ctx.acall(wait_forever, {})).output

    agent = _new_agent(tmp_path, tools=[wait_forever, outer])

    async def stop() -> None:
        await started.wait()
        agent.cancel()

    stopper = asyncio.create_task(stop())
    events = await _chat(agent, ("outer", {}))
    await stopper

    assert [event.type for event in events] == ["tool_start", "tool_start", "tool_done", "tool_done", "cancelled"]
    assert _done(events, "call_1/1") == ToolDoneEvent(
        tool_use_id="call_1/1", output="error: cancelled", is_error=True, parent_tool_use_id="call_1"
    )


async def test_a_run_stop_ends_a_nested_call_as_cancelled(tmp_path: Path) -> None:
    calls: list[asyncio.Future[ToolExecutionResult]] = []

    @tool
    async def wait_forever() -> str:
        """Never returns."""
        asyncio.get_running_loop().call_soon(agent.cancel)
        await asyncio.Event().wait()
        return "unreachable"

    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Let the nested call end by itself when the run stops."""
        calls.append(ctx.start_call(wait_forever, {}))
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.wait(calls)
        return "wound down"

    agent = _new_agent(tmp_path, tools=[wait_forever, outer])
    async with asyncio.timeout(5):
        events = await _chat(agent, ("outer", {}))

    assert [call.cancelled() for call in calls] == [True]
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == "wound down"


async def test_closing_the_stream_releases_a_nested_call_waiting_for_the_consumer(tmp_path: Path) -> None:
    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Make a nested call."""
        return (await ctx.acall(note, {})).output

    agent = _new_agent(tmp_path, tools=[note, outer])
    adapter = _FakeProviderAdapter([_tool_turn("outer", call_id="call_1")])
    with patch("mycode.agent.get_provider_adapter", return_value=adapter):
        stream = agent.achat("go")
        async for event in stream:
            # Leave while the nested call waits for this event to be taken.
            if isinstance(event, ToolStartEvent) and event.parent_tool_use_id == "call_1":
                break
        async with asyncio.timeout(5):
            await stream.aclose()


async def test_a_nested_call_left_running_ends_with_its_caller(tmp_path: Path) -> None:
    started = asyncio.Event()
    finished = False

    @tool
    async def slow() -> str:
        """Take a long time."""
        nonlocal finished
        started.set()
        await asyncio.sleep(30)
        finished = True
        return "late"

    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Start a nested call and return without waiting for it."""
        ctx.start_call(slow, {})
        await started.wait()
        return "left"

    async with asyncio.timeout(5):
        events = await _chat(_new_agent(tmp_path, tools=[slow, outer]), ("outer", {}))

    assert not finished
    assert [(event.type, getattr(event, "tool_use_id", None)) for event in events[:4]] == [
        ("tool_start", None),
        ("tool_start", None),
        ("tool_done", "call_1/1"),
        ("tool_done", "call_1"),
    ]
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == "left"


async def test_giving_up_a_call_cancels_its_tool_whatever_its_own_calls_return(tmp_path: Path) -> None:
    waiting = asyncio.Event()
    resumed = False

    @tool
    async def leaf() -> str:
        """Return a result when cancelled."""
        waiting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return "cleaned up"
        return "unreachable"

    @tool
    async def middle(ctx: ToolContext[None]) -> str:
        """Wait for a nested call, then for something that never comes."""
        nonlocal resumed
        await ctx.acall(leaf, {})
        resumed = True
        await asyncio.Event().wait()
        return "unreachable"

    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Start a nested call and return without waiting for it."""
        ctx.start_call(middle, {})
        await waiting.wait()
        return "left"

    async with asyncio.timeout(5):
        events = await _chat(_new_agent(tmp_path, tools=[leaf, middle, outer]), ("outer", {}))

    assert not resumed
    assert _done(events, "call_1/1/1").output == "error: cancelled"
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == "left"


async def test_a_nested_call_refused_while_stopping_the_run_keeps_its_refusal(tmp_path: Path) -> None:
    hooks = Hooks()

    @tool
    def save(name: str, text: str) -> str:
        """Save a note."""
        return f"saved {name}"

    @tool
    async def outer(ctx: ToolContext[None]) -> str:
        """Make a nested call, then wait for something that never comes."""
        await ctx.acall(save, {"name": "a", "text": "t"})
        await asyncio.Event().wait()
        return "unreachable"

    agent = _new_agent(tmp_path, tools=[save, outer], hooks=hooks)

    @hooks.before_tool
    async def review(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
        if ctx.tool_name != "save":
            return None
        agent.cancel()
        await asyncio.sleep(0)
        return ToolExecutionResult(output="error: permission denied by user", is_error=True)

    # The stop reaches the waiting tool although its nested call still returns a result.
    async with asyncio.timeout(5):
        events = await _chat(agent, ("outer", {}))

    assert events[-1].type == "cancelled"
    assert _done(events, "call_1/1").output == "error: permission denied by user"
    assert _done(events).output == "error: cancelled"


# ---------------------------------------------------------------------------
# Parallel tool execution
# ---------------------------------------------------------------------------


def _tool_calls(*calls: tuple[str, dict[str, object]]) -> list[ProviderStreamEvent]:
    blocks: list[ContentBlock] = [
        {"type": "tool_use", "id": f"call-{index}", "name": name, "input": tool_input}
        for index, (name, tool_input) in enumerate(calls)
    ]
    return _assistant_turn(*blocks)


def _tool_events(events: list[Event]) -> list[tuple[str, str]]:
    return [
        (event.type, event.tool_call["id"] if isinstance(event, ToolStartEvent) else event.tool_use_id)
        for event in events
        if isinstance(event, ToolStartEvent | ToolDoneEvent)
    ]


def _persisted_tool_results(agent: Agent) -> list[ContentBlock]:
    return next(m["content"] for m in reversed(agent.messages) if any(b["type"] == "tool_result" for b in m["content"]))


class TestParallelTools:
    async def test_parallel_safe_calls_overlap_and_other_calls_run_alone(self, tmp_path: Path) -> None:
        log: list[str] = []
        fast_done = asyncio.Event()

        @tool(parallel_safe=True)
        async def slow() -> str:
            """Finish only after the fast call has finished."""
            log.append("slow start")
            await fast_done.wait()
            log.append("slow end")
            return "slow"

        @tool(parallel_safe=True)
        async def fast() -> str:
            """Finish at once."""
            log.append("fast")
            fast_done.set()
            return "fast"

        @tool
        async def serial() -> str:
            """Run alone."""
            log.append("serial")
            return "serial"

        agent = _new_agent(tmp_path, tools=[slow, fast, serial])
        adapter = _FakeProviderAdapter(
            [_tool_calls(("slow", {}), ("fast", {}), ("serial", {}), ("fast", {})), _text_turn()]
        )
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                events = await _collect_events(agent.achat("go"))

        assert log == ["slow start", "fast", "slow end", "serial", "fast"]
        assert _tool_events(events) == [
            ("tool_start", "call-0"),
            ("tool_start", "call-1"),
            ("tool_done", "call-1"),
            ("tool_done", "call-0"),
            ("tool_start", "call-2"),
            ("tool_done", "call-2"),
            ("tool_start", "call-3"),
            ("tool_done", "call-3"),
        ]
        # Results keep the call order, not the finishing order.
        assert _persisted_tool_results(agent) == [
            tool_result_block(tool_use_id="call-0", output="slow"),
            tool_result_block(tool_use_id="call-1", output="fast"),
            tool_result_block(tool_use_id="call-2", output="serial"),
            tool_result_block(tool_use_id="call-3", output="fast"),
        ]

    async def test_before_tool_hooks_take_turns_while_calls_overlap(self, tmp_path: Path) -> None:
        log: list[str] = []
        started: set[str] = set()
        all_started = asyncio.Event()

        @tool(parallel_safe=True)
        async def probe(name: str) -> str:
            """Finish once every probe has started."""
            started.add(name)
            if len(started) == 2:
                all_started.set()
            await all_started.wait()
            return name

        hooks = Hooks()

        @hooks.before_tool
        async def review(ctx: ToolHookContext[None]) -> None:
            log.append(f"review {ctx.tool_input['name']}")
            await asyncio.sleep(0)
            log.append(f"reviewed {ctx.tool_input['name']}")

        agent = _new_agent(tmp_path, tools=[probe], hooks=hooks)
        adapter = _FakeProviderAdapter([_tool_calls(("probe", {"name": "a"}), ("probe", {"name": "b"})), _text_turn()])
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                await _collect_events(agent.achat("go"))

        assert log == ["review a", "reviewed a", "review b", "reviewed b"]
        assert _persisted_tool_results(agent) == [
            tool_result_block(tool_use_id="call-0", output="a"),
            tool_result_block(tool_use_id="call-1", output="b"),
        ]

    async def test_a_hook_stop_cancels_running_and_waiting_calls(self, tmp_path: Path) -> None:
        running = asyncio.Event()
        reviewed: list[str] = []

        @tool(parallel_safe=True)
        async def work(name: str) -> str:
            """Run until cancelled."""
            running.set()
            await asyncio.Event().wait()
            return name

        hooks = Hooks()
        agent = _new_agent(tmp_path, tools=[work], hooks=hooks)

        @hooks.before_tool
        async def review(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
            name = str(ctx.tool_input["name"])
            reviewed.append(name)
            if name != "b":
                return None
            # Denied while "a" runs and "c" waits for its review.
            await running.wait()
            agent.cancel()
            return ToolExecutionResult(output="error: denied", is_error=True)

        adapter = _FakeProviderAdapter(
            [_tool_calls(("work", {"name": "a"}), ("work", {"name": "b"}), ("work", {"name": "c"}))]
        )
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                events = await _collect_events(agent.achat("go"))

        assert reviewed == ["a", "b"]
        assert events[-1] == CancelledEvent()
        assert _persisted_tool_results(agent) == [
            tool_result_block(tool_use_id="call-0", output="error: cancelled", is_error=True),
            tool_result_block(tool_use_id="call-1", output="error: denied", is_error=True),
            tool_result_block(tool_use_id="call-2", output="error: cancelled", is_error=True),
        ]

    async def test_a_runtime_failure_stops_the_other_calls_at_once(self, tmp_path: Path) -> None:
        # A BaseException passes the tool error handling, as a fault in the runtime itself would.
        class RuntimeFault(BaseException):
            pass

        sibling_cancelled = asyncio.Event()

        @tool(parallel_safe=True)
        async def blocked() -> str:
            """Wait until cancelled."""
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                sibling_cancelled.set()
                raise
            return ""

        @tool(parallel_safe=True)
        async def fault() -> str:
            """Fail outside the tool error contract."""
            await asyncio.sleep(0)
            raise RuntimeFault

        agent = _new_agent(tmp_path, tools=[blocked, fault])
        adapter = _FakeProviderAdapter([_tool_calls(("blocked", {}), ("fault", {}))])
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                with pytest.raises(RuntimeFault):
                    await _collect_events(agent.achat("go"))

        assert sibling_cancelled.is_set()


# ---------------------------------------------------------------------------
# Cancellation and active-operation lifecycle
# ---------------------------------------------------------------------------


class _SlowProviderAdapter:
    def __init__(self) -> None:
        self.closed = asyncio.Event()

    async def stream_turn(self, _request):
        try:
            yield ThinkingDelta("working")
            await asyncio.Event().wait()
        finally:
            self.closed.set()


class _CancelledCompactAdapter:
    def __init__(self, agent: Agent):
        self.agent = agent
        self.requests = 0

    async def stream_turn(self, _request):
        self.requests += 1
        if self.requests == 1:
            # The tool loop continues, so the next request checks the threshold.
            yield _tool_turn("ping", meta={"usage": {"total_tokens": 90}})[0]
            return
        self.agent.cancel()
        raise asyncio.CancelledError


async def _athrow_cancel(stream: AsyncGenerator[Event, None]) -> None:
    await stream.athrow(asyncio.CancelledError())


async def _task_cancel(stream: AsyncGenerator[Event, None]) -> None:
    task = asyncio.create_task(anext(stream))
    asyncio.get_running_loop().call_soon(task.cancel)
    await task


class TestAgentCancel:
    async def test_active_operation_rejects_concurrent_operations_and_mutations(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path)
        adapter = _SlowProviderAdapter()

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            stream = agent.achat("hello")
            assert await anext(stream) == ReasoningEvent(delta="working")

            history = deepcopy(agent.messages)
            with pytest.raises(RuntimeError, match="already has an active operation"):
                await anext(agent.achat("intrude"))
            with pytest.raises(RuntimeError, match="already has an active operation"):
                await agent.acompact()
            with pytest.raises(RuntimeError, match="cannot clear history during an active operation"):
                agent.clear()
            with pytest.raises(RuntimeError, match="cannot switch model during an active operation"):
                agent.set_model("claude-sonnet-4-5")
            assert agent.messages == history

            await stream.aclose()

    async def test_cancel_stops_inflight_provider_stream(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path)
        adapter = _SlowProviderAdapter()

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            stream = agent.achat("hello")
            assert await anext(stream) == ReasoningEvent(delta="working")
            agent.cancel()
            done = await anext(stream)
            assert isinstance(done, ReasoningDoneEvent)
            assert await anext(stream) == CancelledEvent()

        assert adapter.closed.is_set()
        assert agent.messages[-1]["role"] == "assistant"
        assert agent.messages[-1]["content"] == [
            {"type": "thinking", "text": "working", "meta": {"duration_ms": done.duration_ms}}
        ]
        assert agent.messages[-1]["meta"]["provider"] == "openai"
        assert agent.messages[-1]["meta"]["model"] == "gpt-5.5"
        assert agent.messages[-1]["meta"]["stop_reason"] == "cancelled"
        assert SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id) == agent.messages

        # Reuse is allowed while the first generator is still at its terminal yield.
        with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([_text_turn("next")])):
            follow_up = await _collect_events(agent.achat("next"))
            assert not any(event.type in {"cancelled", "error"} for event in follow_up)
        await stream.aclose()

    @pytest.mark.parametrize(
        "interrupt",
        [
            pytest.param(_athrow_cancel, id="athrow"),
            pytest.param(_task_cancel, id="task-cancel"),
        ],
    )
    async def test_caller_cancel_stops_inflight_provider_stream(
        self,
        tmp_path: Path,
        interrupt: Callable[[AsyncGenerator[Event, None]], Awaitable[None]],
    ) -> None:
        agent = _new_agent(tmp_path)
        adapter = _SlowProviderAdapter()

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            stream = agent.achat("hello")
            assert await anext(stream) == ReasoningEvent(delta="working")
            with pytest.raises(asyncio.CancelledError):
                await interrupt(stream)

        assert adapter.closed.is_set()
        assert agent.messages[-1]["role"] == "assistant"
        assert agent.messages[-1]["content"] == [
            {"type": "thinking", "text": "working", "meta": {"duration_ms": pytest.approx(0, abs=1000)}}
        ]
        assert agent.messages[-1]["meta"]["provider"] == "openai"
        assert agent.messages[-1]["meta"]["model"] == "gpt-5.5"
        assert agent.messages[-1]["meta"]["stop_reason"] == "cancelled"
        assert SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id) == agent.messages

        with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([_text_turn("next")])):
            follow_up = await _collect_events(agent.achat("next"))
            assert not any(event.type in {"cancelled", "error"} for event in follow_up)
        await stream.aclose()

    async def test_aclose_releases_provider_and_operation(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path)
        adapter = _SlowProviderAdapter()
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            stream = agent.achat("hello")
            assert (await anext(stream)).type == "reasoning"
            await asyncio.wait_for(stream.aclose(), 2)
        assert adapter.closed.is_set()
        stored = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
        assert stored[-1]["role"] == "assistant"
        assert stored[-1]["meta"]["stop_reason"] == "cancelled"
        thinking = stored[-1]["content"][0]
        assert thinking["type"] == "thinking"
        assert thinking["text"] == "working"
        agent.clear()

    async def test_cancelled_automatic_compaction_emits_cancelled(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path, context_window=100, compact_threshold=0.8)
        adapter = _CancelledCompactAdapter(agent)

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = await _collect_events(agent.achat("hello"))

        assert adapter.requests == 2
        assert [event.type for event in events] == ["usage", "tool_start", "tool_done", "cancelled"]
        assert events[-1] == CancelledEvent()

    async def test_cancel_after_assistant_persist_does_not_start_tools(self, tmp_path: Path) -> None:
        agent = _new_agent(tmp_path, tools=[_PING_TOOL])

        async def on_persist(message: ConversationMessage) -> None:
            if message.get("role") == "assistant":
                agent.cancel()

        adapter = _FakeProviderAdapter([_tool_turn("ping", {"text": "hello"})])

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            events = _chat_events(await _collect_events(agent.achat("hello", on_persist=on_persist)))

        assert events == [CancelledEvent()]
        assert agent.messages[-1]["role"] == "assistant"

    @pytest.mark.parametrize("streams_output", [False, True])
    def test_cancel_stops_async_tool_from_another_thread(
        self,
        monkeypatch: pytest.MonkeyPatch,
        streams_output: bool,
    ) -> None:
        monkeypatch.setenv("PYTHONASYNCIODEBUG", "1")
        started = threading.Event()
        cleaned_up = threading.Event()

        @tool(streams_output=streams_output)
        async def wait_forever(ctx: ToolContext[None]) -> None:
            """Wait until the tool is cancelled."""

            if ctx.emit:
                ctx.emit("working")
                await asyncio.sleep(0)
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned_up.set()

        agent = Agent(
            model="gpt-5.5",
            provider="openai",
            tools=[wait_forever],
        )
        adapter = _FakeProviderAdapter([_tool_turn("wait_forever")])
        results: list[RunResult] = []
        run_thread = threading.Thread(target=lambda: results.append(agent.run("start")), daemon=True)

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            run_thread.start()
            assert started.wait(timeout=2)
            agent.cancel()
            run_thread.join(timeout=2)

        assert not run_thread.is_alive()
        assert cleaned_up.is_set()
        assert len(results) == 1
        assert results[0].cancelled
        assert results[0].error is None
        events = _chat_events(results[0].events)
        assert [event.type for event in events] == ["tool_start", "tool_done", "cancelled"]
        assert events[-2] == ToolDoneEvent(tool_use_id="call-1", output="error: cancelled", is_error=True)

    @pytest.mark.parametrize("streams_output", [False, True])
    async def test_cancel_preserves_tool_cleanup_and_skips_remaining_calls(
        self, tmp_path: Path, streams_output: bool
    ) -> None:
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        skipped_calls: list[str] = []

        @tool(streams_output=streams_output)
        async def finish_on_cancel() -> ToolExecutionResult:
            """Return a final result while handling cancellation."""

            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                assert current is not None
                current.uncancel()
                cleaning.set()
                await release.wait()
                return ToolExecutionResult(
                    output="cancelled cleanly", content=[{"type": "text", "text": "kept"}], metadata={"cleaned": True}
                )
            raise AssertionError("unreachable")

        @tool
        def skipped() -> str:
            """Must not run after cancellation."""
            skipped_calls.append("ran")
            return "unexpected"

        agent = _new_agent(tmp_path, tools=[finish_on_cancel, skipped])
        adapter = _FakeProviderAdapter(
            [
                _assistant_turn(
                    {"type": "tool_use", "id": "call-1", "name": "finish_on_cancel", "input": {}},
                    {"type": "tool_use", "id": "call-2", "name": "skipped", "input": {}},
                )
            ]
        )
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                task = asyncio.create_task(_collect_events(agent.achat("start")))
                await started.wait()
                agent.cancel()
                await cleaning.wait()
                agent.cancel()
                release.set()
                events = _chat_events(await task)

        assert [event.type for event in events] == ["tool_start", "tool_done", "cancelled"]
        assert events[-2] == ToolDoneEvent(
            tool_use_id="call-1",
            output="cancelled cleanly",
            is_error=True,
            content=[{"type": "text", "text": "kept"}],
            metadata={"cleaned": True},
        )
        assert skipped_calls == []

    @pytest.mark.parametrize("streams_output", [False, True])
    async def test_external_cancel_propagates_even_when_tool_swallows_cancel(
        self, tmp_path: Path, streams_output: bool
    ) -> None:
        started = asyncio.Event()

        @tool(streams_output=streams_output)
        async def swallow() -> str:
            """Return a result after receiving cancellation."""
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "swallowed"
            raise AssertionError("unreachable")

        agent = _new_agent(tmp_path, tools=[swallow])
        adapter = _FakeProviderAdapter([_tool_turn("swallow", call_id="cancel-call")])
        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            async with asyncio.timeout(2):
                task = asyncio.create_task(_collect_events(agent.achat("cancel")))
                await started.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    @pytest.mark.parametrize("streams_output", [False, True])
    async def test_caller_timeout_propagates_even_when_tool_swallows_cancel(
        self, tmp_path: Path, streams_output: bool
    ) -> None:
        started = asyncio.Event()

        @tool(streams_output=streams_output)
        async def swallow() -> str:
            """Return a result after receiving cancellation."""
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "swallowed"
            raise AssertionError("unreachable")

        agent = _new_agent(tmp_path, tools=[swallow])
        adapter = _FakeProviderAdapter([_tool_turn("swallow", call_id="timeout-call")])
        deadline = asyncio.timeout(None)

        async def consume() -> None:
            async with deadline:
                await _collect_events(agent.achat("timeout"))

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            task = asyncio.create_task(consume())
            await asyncio.wait_for(started.wait(), 2)
            deadline.reschedule(asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({task}, timeout=2)
            assert task in done, "agent did not finish after caller timeout"
            with pytest.raises(TimeoutError):
                await task

    async def test_aclose_does_not_interrupt_tool_cleanup(self, tmp_path: Path) -> None:
        cleaning = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        @tool(streams_output=True)
        async def hold(ctx: ToolContext[None]) -> str:
            """Drain resources after cancellation."""
            assert ctx.emit is not None
            ctx.emit("started")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                assert current is not None
                current.uncancel()
                cleaning.set()
                await release.wait()
                finished.set()
                return "cleaned"
            raise AssertionError("unreachable")

        agent = _new_agent(tmp_path, tools=[hold])
        with patch(
            "mycode.agent.get_provider_adapter",
            return_value=_FakeProviderAdapter([_tool_turn("hold", call_id="1")]),
        ):
            async with asyncio.timeout(2):
                stream = agent.achat("go")
                while (await anext(stream)).type != "tool_output":
                    pass
                agent.cancel()
                await cleaning.wait()
                closing = asyncio.create_task(stream.aclose())
                asyncio.get_running_loop().call_soon(release.set)
                await closing
        assert finished.is_set()
        agent.clear()

    async def test_cancel_finishes_started_persistence(self, tmp_path: Path) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def persist(_message: ConversationMessage) -> None:
            started.set()
            await release.wait()

        agent = _new_agent(tmp_path)
        with patch("mycode.agent.get_provider_adapter", return_value=_FakeProviderAdapter([])):
            async with asyncio.timeout(2):
                task = asyncio.create_task(_collect_events(agent.achat("first", on_persist=persist)))
                await started.wait()
                agent.cancel()
                release.set()
                assert (await task)[-1] == CancelledEvent()

        stored = SessionStore(data_dir=tmp_path).load_messages_sync(agent.session_id)
        assert stored == agent.messages
        [user] = stored
        assert user["role"] == "user"
        assert user["content"] == [text_block("first")]


# ---------------------------------------------------------------------------
# Turn usage and cost
# ---------------------------------------------------------------------------


def _billing_facts(usage: UsageEvent) -> dict[str, Any]:
    """A usage event's fields without its wall-clock field, for exact comparison."""

    return {key: value for key, value in asdict(usage).items() if key != "turn_duration_ms"}


class TestTurnUsage:
    @pytest.mark.parametrize(
        ("created_at", "expected_duration_ms"),
        [
            pytest.param("2026-01-01T08:00:00+08:00", 2500, id="record-timestamps"),
            pytest.param("2026-01-01T00:00:00", None, id="timezone-free"),
            pytest.param("not-a-timestamp", None, id="invalid-timestamp"),
            pytest.param("2026-01-01T00:00:03+00:00", 0, id="clock-moved-backwards"),
        ],
    )
    def test_turn_duration_uses_record_timestamps_without_persisting_it(
        self, tmp_path: Path, created_at: str, expected_duration_ms: int | None
    ) -> None:
        ended_at = "2026-01-01T00:00:02.500000+00:00"
        adapter = _FakeProviderAdapter([_text_turn(meta={"created_at": ended_at})])
        agent = _new_agent(tmp_path)
        user: ConversationMessage = {
            "role": "user",
            "content": [text_block("hello")],
            "meta": {"created_at": created_at},
        }

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            result = agent.run(user)

        assert result.usage is not None
        assert result.usage.turn_duration_ms == expected_duration_ms
        records = SessionStore(data_dir=tmp_path).load_raw_messages_sync(agent.session_id)
        assert records == agent.messages
        assert records[0]["meta"]["created_at"] == created_at
        assert records[1]["meta"]["created_at"] == ended_at
        assert all("turn_duration_ms" not in record["meta"] for record in records)

    def test_all_unpriced_turn_has_no_cost_estimate(self, tmp_path: Path) -> None:
        adapter = _FakeProviderAdapter(
            [_text_turn(meta={"usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}})]
        )
        agent = _new_agent(tmp_path)
        agent.model_pricing = None

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            result = agent.run("hello")

        assert result.usage is not None
        assert _billing_facts(result.usage) == {
            "context_tokens": 100,
            "turn_usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10},
            "turn_cost": None,
        }

    def test_usage_events_accumulate_across_tool_turns(self, tmp_path: Path) -> None:
        adapter = _FakeProviderAdapter(
            [
                _tool_turn(
                    "ping",
                    {"text": "hi"},
                    meta={"usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}},
                ),
                _text_turn(meta={"usage": {"total_tokens": 150, "input_tokens": 130, "output_tokens": 20}}),
            ]
        )
        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        agent.model_pricing = {"input": 1.0, "output": 2.0}

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            result = agent.run("hello")

        first, second = [event for event in result.events if event.type == "usage"]
        assert _billing_facts(first) == {
            "context_tokens": 100,
            "turn_usage": {
                "total_tokens": 100,
                "input_tokens": 90,
                "output_tokens": 10,
            },
            "turn_cost": pytest.approx({"input": 0.00009, "output": 0.00002, "total": 0.00011}),
        }
        # Both events time the same turn, so the elapsed value only grows.
        assert first.turn_duration_ms is not None
        assert second.turn_duration_ms is not None
        assert 0 <= first.turn_duration_ms <= second.turn_duration_ms
        assert second.context_tokens == 150
        assert second.turn_usage["total_tokens"] == 250
        assert second.turn_usage["input_tokens"] == 220
        assert second.turn_usage["output_tokens"] == 30
        assert second.turn_cost == pytest.approx({"input": 0.00022, "output": 0.00006, "total": 0.00028})
        assert agent.messages[1]["meta"]["cost"] == pytest.approx(
            {"input": 0.00009, "output": 0.00002, "total": 0.00011}
        )
        assert result.usage == second

    def test_request_without_usage_keeps_known_turn_totals(self, tmp_path: Path) -> None:
        adapter = _FakeProviderAdapter(
            [
                _tool_turn(
                    "ping",
                    {"text": "hi"},
                    meta={"usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}},
                ),
                _text_turn(),
            ]
        )
        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        agent.model_pricing = {"input": 1.0, "output": 2.0}

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            result = agent.run("hello")

        assert result.usage is not None
        assert result.usage.context_tokens is None
        assert result.usage.turn_usage == {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}
        assert result.usage.turn_cost == pytest.approx({"input": 0.00009, "output": 0.00002, "total": 0.00011})

    def test_total_only_request_downgrades_the_turn_cost(self, tmp_path: Path) -> None:
        adapter = _FakeProviderAdapter(
            [
                _tool_turn(
                    "ping",
                    {"text": "hi"},
                    meta={"usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}},
                ),
                _text_turn(
                    meta={
                        "usage": {"total_tokens": 150, "input_tokens": 130, "output_tokens": 20},
                        "cost": {"total": 0.02},
                    }
                ),
            ]
        )
        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        agent.model_pricing = {"input": 1.0, "output": 2.0}

        with patch("mycode.agent.get_provider_adapter", return_value=adapter):
            result = agent.run("hello")

        assert result.usage is not None
        assert result.usage.turn_cost == pytest.approx({"total": 0.02011})

    def test_failed_followup_request_keeps_last_successful_usage(self, tmp_path: Path) -> None:
        class _FailingSecondRequestAdapter:
            def __init__(self) -> None:
                self.requests = 0

            async def stream_turn(self, _request):
                self.requests += 1
                if self.requests == 1:
                    yield _tool_turn(
                        "ping",
                        {"text": "hi"},
                        meta={"usage": {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}},
                    )[0]
                    return
                raise ValueError("boom")

        agent = _new_agent(tmp_path, tools=[_PING_TOOL])
        agent.model_pricing = {"input": 1.0, "output": 2.0}

        with patch("mycode.agent.get_provider_adapter", return_value=_FailingSecondRequestAdapter()):
            result = agent.run("hello")

        assert result.error == "boom"
        assert len([event for event in result.events if event.type == "usage"]) == 1
        assert result.events[-1].type == "error"
        assert result.usage is not None
        assert result.usage.context_tokens == 100
        assert result.usage.turn_usage == {"total_tokens": 100, "input_tokens": 90, "output_tokens": 10}
