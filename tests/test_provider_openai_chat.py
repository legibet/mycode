from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from mycode.messages import ConversationMessage
from mycode.providers import DeepSeekAdapter, OpenAIChatAdapter, OpenRouterAdapter, ZAIAdapter
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent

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
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self._chunks:
            yield chunk


def _request(**overrides: Any) -> ProviderRequest:
    base = ProviderRequest(
        provider="openai_chat",
        model="test-model",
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


async def _stream_turn(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIChatAdapter,
    request: ProviderRequest,
    *,
    chunks: list[Any] | None = None,
) -> tuple[list[ProviderStreamEvent], dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> _FakeStream:
            captured.append(kwargs)
            return _FakeStream(chunks or [])

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeClient:
        chat = _FakeChat()

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("openai.AsyncOpenAI", lambda **_kwargs: _FakeClient())
    streamed = [event async for event in adapter.stream_turn(request)]
    assert len(captured) == 1
    return streamed, captured[0]


async def test_openai_chat_serializes_user_image_and_pdf_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIChatAdapter(),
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

    assert sent["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "review"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_PNG_B64}"}},
                {
                    "type": "file",
                    "file": {
                        "filename": "report.pdf",
                        "file_data": f"data:application/pdf;base64,{_PDF_B64}",
                    },
                },
            ],
        }
    ]


async def test_openai_chat_replays_foreign_thinking_as_assistant_content(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIChatAdapter(),
        _request(
            model="target-model",
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need the tool first."},
                        {"type": "text", "text": "I will inspect the file."},
                    ],
                    "meta": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
                }
            ],
        ),
    )

    assert sent["messages"] == [{"role": "assistant", "content": "Need the tool first.\nI will inspect the file."}]


async def test_openrouter_replays_foreign_thinking_through_reasoning_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenRouterAdapter(),
        _request(
            model="openai/gpt-5.6",
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need the tool first."},
                        {"type": "text", "text": "I will inspect the file."},
                    ],
                    "meta": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
                }
            ],
        ),
    )

    assert sent["messages"] == [
        {"role": "assistant", "content": "I will inspect the file.", "reasoning": "Need the tool first."}
    ]


async def test_openrouter_preserves_structured_reasoning_across_models(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = OpenRouterAdapter()
    reasoning_details = [
        {
            "type": "reasoning.text",
            "text": "first",
            "signature": "signature",
            "id": "reasoning-1",
            "format": "anthropic-claude-v1",
            "index": 0,
        },
        {
            "type": "reasoning.encrypted",
            "data": "encrypted",
            "id": "reasoning-2",
            "format": "anthropic-claude-v1",
            "index": 1,
        },
    ]
    chunks = [
        _Obj(
            id="response-1",
            model="anthropic/claude-sonnet-4.6",
            usage=None,
            choices=[
                _Obj(
                    finish_reason=None,
                    delta=_Obj(
                        reasoning="first",
                        reasoning_details=[reasoning_details[0]],
                        content=None,
                        tool_calls=[],
                    ),
                )
            ],
        ),
        _Obj(
            id="response-1",
            model="anthropic/claude-sonnet-4.6",
            usage=None,
            choices=[
                _Obj(
                    finish_reason="stop",
                    delta=_Obj(
                        reasoning=" second",
                        reasoning_details=[reasoning_details[1]],
                        content="answer",
                        tool_calls=[],
                    ),
                )
            ],
        ),
    ]

    first_events, _ = await _stream_turn(
        monkeypatch,
        adapter,
        _request(model="anthropic/claude-sonnet-4.6"),
        chunks=chunks,
    )
    stored_message = _final_message(first_events)
    block = stored_message["content"][0]
    assert block["type"] == "thinking"
    assert block["text"] == "first second"

    _, second_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(
            model="openai/gpt-5.6",
            messages=[stored_message, {"role": "user", "content": [{"type": "text", "text": "continue"}]}],
        ),
    )
    assert second_sent["messages"][0]["reasoning_details"] == reasoning_details


@pytest.mark.parametrize(
    ("reasoning_field", "thinking_text", "expected_value"),
    [
        pytest.param("reasoning_content", "Need to run tests.", "Need to run tests.", id="reasoning-content-text"),
        pytest.param("reasoning_content", "", None, id="reasoning-content-empty-marker"),
        pytest.param("reasoning", "think", "think", id="reasoning-text"),
    ],
)
async def test_openai_chat_replays_its_native_reasoning_field(
    monkeypatch: pytest.MonkeyPatch,
    reasoning_field: str,
    thinking_text: str,
    expected_value: str | None,
) -> None:
    adapter = OpenAIChatAdapter()
    chunks = [
        _Obj(
            id="response-1",
            model="resolved-model-version",
            usage=None,
            choices=[
                _Obj(
                    finish_reason="stop",
                    delta=_Obj(content="done", tool_calls=[], **{reasoning_field: thinking_text}),
                )
            ],
        )
    ]

    first_events, _ = await _stream_turn(monkeypatch, adapter, _request(), chunks=chunks)
    stored_message = _final_message(first_events)

    _, second_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(messages=[stored_message, {"role": "user", "content": [{"type": "text", "text": "continue"}]}]),
    )

    assert second_sent["messages"][0][reasoning_field] == expected_value


@pytest.mark.parametrize(
    ("adapter", "reasoning_effort", "expected_fields"),
    [
        pytest.param(
            OpenAIChatAdapter(),
            "vendor-specific",
            {"reasoning_effort": "vendor-specific"},
            id="openai-chat",
        ),
        pytest.param(
            DeepSeekAdapter(),
            "vendor-specific",
            {"reasoning_effort": "vendor-specific", "extra_body": {"thinking": {"type": "enabled"}}},
            id="deepseek-enabled",
        ),
        pytest.param(
            DeepSeekAdapter(),
            "none",
            {"extra_body": {"thinking": {"type": "disabled"}}},
            id="deepseek-none-disables-thinking",
        ),
        pytest.param(
            ZAIAdapter(),
            "vendor-specific",
            {
                "reasoning_effort": "vendor-specific",
                "extra_body": {"thinking": {"type": "enabled", "clear_thinking": False}},
            },
            id="zai-with-effort",
        ),
        pytest.param(
            ZAIAdapter(),
            None,
            {"extra_body": {"thinking": {"type": "enabled", "clear_thinking": False}}},
            id="zai-default",
        ),
        pytest.param(
            OpenRouterAdapter(),
            "vendor-specific",
            {"extra_body": {"reasoning": {"effort": "vendor-specific"}}},
            id="openrouter",
        ),
    ],
)
async def test_chat_adapters_forward_reasoning_effort_in_their_wire_format(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIChatAdapter,
    reasoning_effort: str | None,
    expected_fields: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(model="unlisted-model", reasoning_effort=reasoning_effort),
    )

    assert {key: sent[key] for key in ("reasoning_effort", "extra_body") if key in sent} == expected_fields


@pytest.mark.parametrize(
    ("adapter", "legacy_max_tokens", "expected_field"),
    [
        pytest.param(OpenAIChatAdapter(), False, "max_completion_tokens", id="openai-chat"),
        pytest.param(OpenAIChatAdapter(), True, "max_tokens", id="openai-chat-legacy"),
        pytest.param(DeepSeekAdapter(), False, "max_tokens", id="deepseek"),
        pytest.param(ZAIAdapter(), False, "max_tokens", id="zai"),
        pytest.param(OpenRouterAdapter(), False, "max_completion_tokens", id="openrouter"),
    ],
)
async def test_chat_adapters_send_max_tokens_in_their_wire_field(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIChatAdapter,
    legacy_max_tokens: bool,
    expected_field: str,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(legacy_max_tokens=legacy_max_tokens),
    )

    assert {key: sent[key] for key in ("max_tokens", "max_completion_tokens") if key in sent} == {expected_field: 4096}


async def test_openai_chat_normalizes_usage_details(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [
        _Obj(
            id="response-1",
            usage=_Obj(
                prompt_tokens=1_000,
                prompt_tokens_details=_Obj(cached_tokens=700),
                completion_tokens=80,
                completion_tokens_details=_Obj(reasoning_tokens=60),
                total_tokens=1_080,
                # A non-OpenRouter `cost` extension has unknown semantics.
                cost=0.0123,
            ),
            choices=[_Obj(finish_reason="stop", delta=_Obj(content="done", tool_calls=[]))],
        )
    ]

    events, _ = await _stream_turn(monkeypatch, OpenAIChatAdapter(), _request(), chunks=chunks)

    meta = _final_message(events)["meta"]
    assert meta["stop_reason"] == "stop"
    assert meta["usage"] == {
        "total_tokens": 1_080,
        "input_tokens": 1_000,
        "cache_read_tokens": 700,
        "output_tokens": 80,
        "reasoning_tokens": 60,
    }
    assert "cost" not in meta


async def test_deepseek_falls_back_to_its_cache_hit_extension_field(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [
        _Obj(
            id="response-1",
            usage=_Obj(
                prompt_tokens=100,
                prompt_cache_hit_tokens=80,
                prompt_cache_miss_tokens=20,
                completion_tokens=10,
                total_tokens=110,
            ),
            choices=[_Obj(finish_reason="stop", delta=_Obj(content="done", tool_calls=[]))],
        )
    ]

    events, _ = await _stream_turn(
        monkeypatch,
        DeepSeekAdapter(),
        _request(model="deepseek-chat"),
        chunks=chunks,
    )

    assert _final_message(events)["meta"]["usage"] == {
        "total_tokens": 110,
        "input_tokens": 100,
        "cache_read_tokens": 80,
        "output_tokens": 10,
    }


async def test_openrouter_stores_the_charged_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [
        _Obj(
            id="response-1",
            usage=_Obj(prompt_tokens=100, completion_tokens=10, total_tokens=110, cost=0.0123),
            choices=[_Obj(finish_reason="stop", delta=_Obj(content="done", tool_calls=[]))],
        )
    ]

    events, sent = await _stream_turn(
        monkeypatch,
        OpenRouterAdapter(),
        _request(model="vendor/model"),
        chunks=chunks,
    )

    # Usage accounting is on by default at OpenRouter; no opt-in is sent.
    assert "extra_body" not in sent
    assert _final_message(events)["meta"]["cost"] == {"total": 0.0123}


async def test_deepseek_tool_turn_round_trips_calls_results_and_reasoning_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = DeepSeekAdapter()

    def _tool_delta(index: int, call_id: str | None, name: str | None, arguments: str) -> _Obj:
        return _Obj(index=index, id=call_id, function=_Obj(name=name, arguments=arguments))

    def _chunk(*tool_calls: _Obj, reasoning: str | None = None, finish_reason: str | None = None) -> _Obj:
        delta = _Obj(content=None, tool_calls=list(tool_calls), reasoning_content=reasoning)
        return _Obj(id="response-1", usage=None, choices=[_Obj(finish_reason=finish_reason, delta=delta)])

    # Each call's arguments arrive in pieces, keyed by index; only the first piece has the id and name.
    chunks = [
        _chunk(reasoning=""),
        _chunk(_tool_delta(0, "call_1", "read", '{"pa')),
        _chunk(_tool_delta(1, "call_2", "bash", '{"command": "ls"}')),
        _chunk(_tool_delta(0, None, None, 'th": "x.py"}'), finish_reason="tool_calls"),
    ]
    first_events, _ = await _stream_turn(monkeypatch, adapter, _request(model="deepseek-flash"), chunks=chunks)
    assistant = _final_message(first_events)

    assert [block for block in assistant["content"] if block["type"] == "tool_use"] == [
        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
        {"type": "tool_use", "id": "call_2", "name": "bash", "input": {"command": "ls"}},
    ]

    history: list[ConversationMessage] = [
        {"role": "user", "content": [{"type": "text", "text": "build it"}]},
        assistant,
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "output": "contents of x.py", "is_error": False},
                {"type": "tool_result", "tool_use_id": "call_2", "output": "x.py", "is_error": False},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "text", "text": "use sqlite"}],
            "meta": {"steer": True, "input_ids": ["c1"]},
        },
    ]
    _, sent = await _stream_turn(monkeypatch, adapter, _request(model="deepseek-flash", messages=history))

    assert sent["messages"] == [
        {"role": "user", "content": "build it"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": '{"path": "x.py"}'}},
                {"id": "call_2", "type": "function", "function": {"name": "bash", "arguments": '{"command": "ls"}'}},
            ],
            "reasoning_content": None,
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "contents of x.py"},
        {"role": "tool", "tool_call_id": "call_2", "content": "x.py"},
        {"role": "user", "content": "use sqlite"},
    ]
