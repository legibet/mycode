from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import pytest
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseReasoningItem

from mycode import SessionStore
from mycode.messages import ConversationMessage
from mycode.providers import OpenAIResponsesAdapter, XAIAdapter
from mycode.providers.base import (
    MessageDone,
    ProviderError,
    ProviderRequest,
    ProviderStreamEvent,
    StreamStarted,
    ThinkingDelta,
    ToolCallStarted,
)
from mycode.tools import ToolSpec
from mycode.tools import tool as define_tool

_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1X8AAAAASUVORK5CYII="
_PDF_B64 = "JVBERi0xLjcKMSAwIG9iago8PD4+CmVuZG9iagp0cmFpbGVyCjw8Pj4KJSVFT0YK"


class _Obj:
    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)

    def model_dump(self, **_kwargs: Any) -> dict[str, Any]:
        def _dump(value: Any) -> Any:
            if hasattr(value, "model_dump"):
                return value.model_dump()
            if isinstance(value, list):
                return [_dump(item) for item in value]
            if isinstance(value, dict):
                return {key: _dump(item) for key, item in value.items()}
            return value

        return {key: _dump(value) for key, value in self.__dict__.items()}


class _FakeStream:
    def __init__(self, events: Iterable[Any]) -> None:
        self._events = events

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in self._events:
            yield event


def _request(**overrides: Any) -> ProviderRequest:
    base = ProviderRequest(
        provider="openai",
        model="gpt-5.4",
        session_id=None,
        messages=[],
        system="",
        tools=[],
        max_tokens=4096,
        api_key="test-key",
        api_base=None,
    )
    return replace(base, **overrides)


def _final_message(events: list[ProviderStreamEvent]) -> ConversationMessage:
    done = events[-1]
    assert isinstance(done, MessageDone)
    return done.message


def _completed_event(response: Any = None) -> _Obj:
    return _Obj(
        type="response.completed",
        response=response or _Obj(id="resp_1", model="gpt-5.4", status="completed", output=[]),
    )


async def _stream_turn(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIResponsesAdapter,
    request: ProviderRequest,
    *,
    events: Iterable[Any] | None = None,
) -> tuple[list[ProviderStreamEvent], dict[str, Any]]:
    captured: list[dict[str, Any]] = []
    stream_events = [_completed_event()] if events is None else events

    class _FakeResponses:
        async def create(self, **kwargs: Any) -> _FakeStream:
            captured.append(kwargs)
            return _FakeStream(stream_events)

    class _FakeClient:
        responses = _FakeResponses()

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("openai.AsyncOpenAI", lambda **_kwargs: _FakeClient())
    streamed = [event async for event in adapter.stream_turn(request)]
    assert len(captured) == 1
    return streamed, captured[0]


async def test_openai_responses_serializes_user_image_and_pdf_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "review"},
                        {"type": "image", "data": _PNG_B64, "mime_type": "image/png"},
                        {"type": "document", "data": _PDF_B64, "mime_type": "application/pdf", "name": "report.pdf"},
                    ],
                }
            ]
        ),
    )

    assert sent["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "review"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{_PNG_B64}"},
                {
                    "type": "input_file",
                    "filename": "report.pdf",
                    "file_data": f"data:application/pdf;base64,{_PDF_B64}",
                },
            ],
        }
    ]


async def test_openai_responses_serializes_tool_result_images(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.png"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_1",
                            "output": "Read image file [image/png]",
                            "content": [
                                {"type": "text", "text": "Read image file [image/png]"},
                                {"type": "image", "data": _PNG_B64, "mime_type": "image/png"},
                            ],
                            "is_error": False,
                        }
                    ],
                },
            ]
        ),
    )

    assert sent["input"] == [
        {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path": "x.png"}'},
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": [
                {"type": "input_text", "text": "Read image file [image/png]"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{_PNG_B64}"},
            ],
        },
    ]


async def test_responses_persist_and_replay_native_output_from_completed_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reasoning = {
        "type": "reasoning",
        "id": "rs_1",
        "status": "completed",
        "summary": [],
        "encrypted_content": "enc_1",
    }
    commentary = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "phase": "commentary",
        "status": "completed",
        "content": [{"type": "output_text", "text": "Checking the file.", "annotations": []}],
    }
    function_call = {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "read",
        "arguments": '{"path": "x.py"}',
        "status": "completed",
        "async": False,
    }
    adapter = OpenAIResponsesAdapter()
    events, _ = await _stream_turn(
        monkeypatch,
        adapter,
        _request(),
        events=[
            _Obj(
                type="response.output_item.done", output_index=0, item=ResponseReasoningItem.model_validate(reasoning)
            ),
            _Obj(
                type="response.output_item.done", output_index=1, item=ResponseOutputMessage.model_validate(commentary)
            ),
            _Obj(
                type="response.output_item.done",
                output_index=2,
                item=ResponseFunctionToolCall.model_validate(function_call),
            ),
            _completed_event(),
        ],
    )

    store = SessionStore(data_dir=tmp_path)
    await store.append_message("session", _final_message(events))
    await store.append_message(
        "session",
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "call_1", "output": "file contents", "is_error": False}],
        },
    )
    history = await store.load_messages("session")
    assistant = history[0]
    assert assistant["role"] == "assistant"
    assert assistant["meta"]["stop_reason"] == "tool_use"
    assert assistant["content"] == [
        {"type": "thinking", "text": "", "meta": {"native": {"item_id": "rs_1", "status": "completed"}}},
        {"type": "text", "text": "Checking the file."},
        {
            "type": "tool_use",
            "id": "call_1",
            "name": "read",
            "input": {"path": "x.py"},
            "meta": {"native": {"item_id": "fc_1", "status": "completed"}},
        },
    ]
    stored_items = assistant["meta"]["native"]["output_items"]
    assert stored_items == [reasoning, commentary, function_call]
    assert stored_items[2]["async"] is False

    _, replay_sent = await _stream_turn(monkeypatch, adapter, _request(messages=history))

    # Replay drops statuses and non-reasoning item IDs, but keeps the call ID.
    assert replay_sent["input"] == [
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc_1"},
        {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "content": [{"type": "output_text", "text": "Checking the file.", "annotations": []}],
        },
        {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path": "x.py"}', "async": False},
        {"type": "function_call_output", "call_id": "call_1", "output": "file contents"},
    ]
    assert replay_sent["input"][2]["async"] is False


async def test_openai_responses_falls_back_to_completed_response_output(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _Obj(
        id="resp_123",
        model="gpt-5.4",
        status="completed",
        usage=_Obj(input_tokens=10, output_tokens=5),
        output=[
            _Obj(type="reasoning", id="rs_1", status="completed", summary=[_Obj(text="think")]),
            _Obj(
                type="message",
                content=[
                    _Obj(
                        type="output_text",
                        text="answer",
                        annotations=[_Obj(type="url_citation", url="https://example.com")],
                    )
                ],
            ),
            _Obj(
                type="function_call",
                id="fc_1",
                call_id="call_1",
                name="read",
                arguments='{"path": "x.py"}',
                status="completed",
            ),
        ],
    )

    events, _ = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(),
        events=[_completed_event(response)],
    )

    message = _final_message(events)
    assert message["meta"]["stop_reason"] == "tool_use"
    assert message["content"] == [
        {
            "type": "thinking",
            "text": "think",
            "meta": {"native": {"item_id": "rs_1", "status": "completed", "summary": [{"text": "think"}]}},
        },
        {
            "type": "text",
            "text": "answer",
            "meta": {"native": {"annotations": [{"type": "url_citation", "url": "https://example.com"}]}},
        },
        {
            "type": "tool_use",
            "id": "call_1",
            "name": "read",
            "input": {"path": "x.py"},
            "meta": {"native": {"item_id": "fc_1", "status": "completed"}},
        },
    ]
    assert [item["type"] for item in message["meta"]["native"]["output_items"]] == [
        "reasoning",
        "message",
        "function_call",
    ]


async def test_openai_responses_drops_foreign_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "double 21"}]},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need the tool first."},
                        {"type": "text", "text": "I will inspect the file."},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
                    ],
                    "meta": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "output": "42", "is_error": False}],
                },
            ]
        ),
    )

    assert sent["input"] == [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "double 21"}]},
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "I will inspect the file."}],
        },
        {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path": "x.py"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "42"},
    ]


async def test_openai_responses_fallback_replay_skips_reasoning_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need the tool first."},
                        {"type": "text", "text": "I will inspect the file."},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
                    ],
                    "meta": {"provider": "openai", "model": "gpt-5.4"},
                }
            ]
        ),
    )

    assert sent["input"] == [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "I will inspect the file."}],
        },
        {"type": "function_call", "call_id": "call_1", "name": "read", "arguments": '{"path": "x.py"}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "error: tool call was interrupted"},
    ]


@pytest.mark.parametrize(
    ("reasoning_effort", "expected_reasoning"),
    [
        pytest.param("high", {"effort": "high", "summary": "auto"}, id="effort-with-summary"),
        pytest.param("none", {"effort": "none"}, id="effort-none-omits-summary"),
    ],
)
async def test_responses_build_stateless_request_payload(
    monkeypatch: pytest.MonkeyPatch,
    reasoning_effort: str,
    expected_reasoning: dict[str, str],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            session_id="session_123",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            system="You are helpful.",
            reasoning_effort=reasoning_effort,
        ),
    )

    assert sent == {
        "model": "gpt-5.4",
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are helpful."}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        ],
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "session_123",
        "max_output_tokens": 4096,
        "reasoning": expected_reasoning,
        "stream": True,
    }


@pytest.mark.parametrize(
    ("code", "retryable"),
    [("server_error", True), ("invalid_prompt", False)],
)
async def test_openai_responses_classifies_stream_failures(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    retryable: bool,
) -> None:
    with pytest.raises(ProviderError) as caught:
        await _stream_turn(
            monkeypatch,
            OpenAIResponsesAdapter(),
            _request(),
            events=[_Obj(type="response.failed", response=_Obj(error=_Obj(code=code, message="request failed")))],
        )

    assert caught.value.reason == "provider_error"
    assert caught.value.retryable is retryable
    assert str(caught.value) == "request failed"


@pytest.mark.parametrize(
    ("reason", "expected_stop_reason"),
    [
        pytest.param("max_output_tokens", "length", id="max-output-tokens"),
        pytest.param("content_filter", "error", id="content-filter"),
    ],
)
async def test_openai_responses_handles_incomplete_stream(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
    expected_stop_reason: str,
) -> None:
    function_call = _Obj(
        type="function_call",
        id="fc_1",
        call_id="call_1",
        name="read",
        arguments='{"path":"pyproject.toml"}',
        status="completed",
    )
    response = _Obj(
        id="resp_123",
        model="gpt-5.4",
        status="incomplete",
        incomplete_details=_Obj(reason=reason),
        usage=_Obj(input_tokens=10, output_tokens=5),
        output=[function_call],
    )

    events, _ = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(),
        events=[
            _Obj(type="response.output_item.done", output_index=0, item=function_call),
            _Obj(type="response.incomplete", response=response),
        ],
    )

    message = _final_message(events)
    assert message["meta"]["stop_reason"] == expected_stop_reason
    block = message["content"][0]
    assert block["type"] == "tool_use"
    assert block["input"] == {"path": "pyproject.toml"}


async def test_openai_responses_preserves_and_replays_invalid_tool_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = OpenAIResponsesAdapter()
    response = _Obj(
        id="resp_123",
        model="gpt-5.4",
        status="completed",
        usage=_Obj(input_tokens=10, output_tokens=5),
        output=[
            _Obj(
                type="function_call",
                id="fc_1",
                call_id="call_1",
                name="websearch",
                arguments='{"recency":month}',
                status="completed",
            )
        ],
    )

    first_events, _ = await _stream_turn(monkeypatch, adapter, _request(), events=[_completed_event(response)])
    stored_message = _final_message(first_events)

    (block,) = stored_message["content"]
    assert block["type"] == "tool_use"
    assert block["id"] == "call_1"
    assert block["input"] == {}
    assert block["meta"]["native"] == {"item_id": "fc_1", "status": "completed"}
    assert block["meta"]["invalid_input"] is True
    assert block["meta"]["raw_arguments"] == '{"recency":month}'
    assert "Expecting value" in block["meta"]["parse_error"]

    _, replay_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(
            messages=[
                stored_message,
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_1",
                            "output": "error: invalid arguments",
                            "is_error": True,
                        }
                    ],
                },
            ]
        ),
    )

    assert replay_sent["input"] == [
        {"type": "function_call", "call_id": "call_1", "name": "websearch", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "error: invalid arguments"},
    ]


async def test_responses_exhausts_stream_after_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    exhausted = False

    def _chunks() -> Iterable[Any]:
        nonlocal exhausted
        yield _completed_event()
        exhausted = True

    events, _ = await _stream_turn(monkeypatch, OpenAIResponsesAdapter(), _request(), events=_chunks())

    assert isinstance(events[-1], MessageDone)
    assert exhausted


@pytest.mark.parametrize(
    ("adapter", "event_type", "item_field", "expected_thinking"),
    [
        pytest.param(
            OpenAIResponsesAdapter(),
            "response.reasoning_summary_text.delta",
            "summary",
            "thinking",
            id="openai-summary",
        ),
        pytest.param(
            OpenAIResponsesAdapter(),
            "response.reasoning_text.delta",
            "content",
            "",
            id="openai-raw-content-ignored",
        ),
        pytest.param(
            XAIAdapter(),
            "response.reasoning_summary_text.delta",
            "summary",
            "thinking",
            id="xai-summary",
        ),
        pytest.param(
            XAIAdapter(),
            "response.reasoning_text.delta",
            "content",
            "thinking",
            id="xai-raw-content",
        ),
    ],
)
async def test_responses_stream_and_persist_reasoning(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIResponsesAdapter,
    event_type: str,
    item_field: str,
    expected_thinking: str,
) -> None:
    item = _Obj(type="reasoning", id="rs_1", **{item_field: [_Obj(text="thinking")]})
    events, _ = await _stream_turn(
        monkeypatch,
        adapter,
        _request(),
        events=[
            _Obj(type="response.output_item.added", output_index=0, item=_Obj(type="reasoning")),
            _Obj(type=event_type, delta="thinking"),
            _Obj(type="response.output_item.done", output_index=0, item=item),
            _Obj(type="response.output_item.added", output_index=1, item=_Obj(type="function_call")),
            _completed_event(),
        ],
    )

    assert events[:-1] == [
        StreamStarted(),
        ThinkingDelta(""),
        *([ThinkingDelta(expected_thinking)] if expected_thinking else []),
        ToolCallStarted(),
    ]
    block = _final_message(events)["content"][0]
    assert block["type"] == "thinking"
    assert block["text"] == expected_thinking


async def test_openai_responses_normalizes_usage_details(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _Obj(
        id="resp_1",
        model="gpt-5.4",
        status="completed",
        usage=_Obj(
            input_tokens=1_000,
            input_tokens_details=_Obj(cached_tokens=800, cache_write_tokens=100),
            output_tokens=50,
            output_tokens_details=_Obj(reasoning_tokens=30),
            total_tokens=1_050,
            cost_in_usd_ticks=9_840_000,
        ),
        output=[],
    )

    events, _ = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(),
        events=[_completed_event(response)],
    )

    meta = _final_message(events)["meta"]
    assert meta["usage"] == {
        "total_tokens": 1_050,
        "input_tokens": 1_000,
        "cache_read_tokens": 800,
        "cache_write_tokens": 100,
        "output_tokens": 50,
        "reasoning_tokens": 30,
    }
    assert "native" not in meta
    assert "cost" not in meta


@pytest.mark.parametrize(
    ("ticks", "expected_cost"),
    [
        pytest.param(9_840_000, {"total": 0.000984}, id="positive-ticks"),
        pytest.param(0, {"total": 0.0}, id="zero-ticks"),
        pytest.param(None, None, id="missing-ticks"),
    ],
)
async def test_xai_normalizes_usage_and_reported_cost(
    monkeypatch: pytest.MonkeyPatch,
    ticks: int | None,
    expected_cost: dict[str, float] | None,
) -> None:
    response = _Obj(
        id="resp_1",
        model="grok-4.7",
        status="completed",
        output=[],
        usage=_Obj(
            input_tokens=756,
            input_tokens_details=_Obj(cached_tokens=512),
            output_tokens=40,
            output_tokens_details=_Obj(reasoning_tokens=28),
            total_tokens=796,
            cost_in_usd_ticks=ticks,
        ),
    )

    events, _ = await _stream_turn(
        monkeypatch,
        XAIAdapter(),
        _request(provider="xai", model="grok-4.7"),
        events=[_completed_event(response)],
    )

    meta = _final_message(events)["meta"]
    assert meta["usage"] == {
        "input_tokens": 756,
        "cache_read_tokens": 512,
        "output_tokens": 40,
        "reasoning_tokens": 28,
        "total_tokens": 796,
    }
    assert meta.get("cost") == expected_cost
    assert ("cost" in meta) is (expected_cost is not None)


async def test_xai_preserves_optional_tool_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"path": {"type": "string"}, "limit": {"type": "integer", "default": 20}},
        "required": ["path"],
    }
    _, sent = await _stream_turn(
        monkeypatch,
        XAIAdapter(),
        _request(
            provider="xai",
            model="grok-4.7",
            tools=[{"name": "read", "description": "Read a file.", "input_schema": schema}],
        ),
    )

    assert sent["tools"] == [{"type": "function", "name": "read", "description": "Read a file.", "parameters": schema}]
    assert schema["required"] == ["path"]
    assert schema["properties"]["limit"] == {"type": "integer", "default": 20}


async def test_openai_responses_serializes_strict_tool_schemas(monkeypatch: pytest.MonkeyPatch) -> None:
    input_schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None},
            "mode": {"type": "string", "enum": ["fast", "safe"], "default": "fast"},
            "edits": {"type": "array", "items": {"$ref": "#/$defs/EditEntry"}},
        },
        "required": ["path", "edits"],
        "$defs": {
            "EditEntry": {
                "type": "object",
                "properties": {
                    "oldText": {"type": "string"},
                    "newText": {"type": "string"},
                },
                "required": ["oldText", "newText"],
            }
        },
    }

    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            tools=[{"name": "patch", "description": "Patch a file.", "input_schema": input_schema}],
        ),
    )

    serialized_tool = sent["tools"][0]
    parameters = serialized_tool["parameters"]
    assert serialized_tool["strict"] is True
    assert parameters["required"] == ["path", "limit", "mode", "edits"]
    assert parameters["additionalProperties"] is False
    assert parameters["properties"]["limit"] == {"anyOf": [{"type": "integer"}, {"type": "null"}]}
    assert parameters["properties"]["mode"] == {"type": ["string", "null"], "enum": ["fast", "safe", None]}
    assert parameters["$defs"]["EditEntry"] == {
        "type": "object",
        "properties": {"oldText": {"type": "string"}, "newText": {"type": "string"}},
        "required": ["oldText", "newText"],
        "additionalProperties": False,
    }


@define_tool
def _choose_enum(mode: Literal["fast", "safe"] = "fast") -> str:
    """Choose a mode."""
    return mode


@define_tool
def _choose_const(mode: Literal["fast"] = "fast") -> str:
    """Choose a mode."""
    return mode


@pytest.mark.parametrize(
    ("literal_tool", "expected_enum"),
    [
        pytest.param(_choose_enum, ["fast", "safe", None], id="multi-value-literal"),
        pytest.param(_choose_const, ["fast", None], id="single-value-const-literal"),
    ],
)
async def test_openai_responses_allows_null_for_optional_literal_tool_fields(
    monkeypatch: pytest.MonkeyPatch,
    literal_tool: ToolSpec,
    expected_enum: list[str | None],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            tools=[
                {
                    "name": literal_tool.name,
                    "description": literal_tool.description,
                    "input_schema": literal_tool.input_schema,
                }
            ],
        ),
    )

    assert sent["tools"][0]["parameters"]["properties"]["mode"] == {
        "type": ["string", "null"],
        "enum": expected_enum,
    }


@pytest.mark.parametrize(
    "filters",
    [{"type": "object", "additionalProperties": {"type": "string"}}, {"type": "object"}],
)
async def test_openai_responses_sends_dynamic_object_schemas_as_written(
    monkeypatch: pytest.MonkeyPatch,
    filters: dict[str, Any],
) -> None:
    # Keep an optional scalar before the dynamic property so an in-place strict-schema pass
    # without deepcopy would mutate ``limit`` before falling back on ``filters``.
    input_schema = {
        "type": "object",
        "properties": {"limit": {"type": "integer", "default": 10}, "filters": dict(filters)},
        "required": ["filters"],
    }

    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIResponsesAdapter(),
        _request(
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            tools=[{"name": "search", "description": "Search entries.", "input_schema": input_schema}],
        ),
    )

    assert sent["tools"][0]["strict"] is False
    assert sent["tools"][0]["parameters"] == {
        "type": "object",
        "properties": {"limit": {"type": "integer", "default": 10}, "filters": filters},
        "required": ["filters"],
    }
