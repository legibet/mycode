from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from mycode.messages import ConversationMessage
from mycode.providers import DeepSeekAdapter, OpenAIChatAdapter, OpenRouterAdapter, ZAIAdapter
from mycode.providers.base import (
    MessageDone,
    ProviderRequest,
    ProviderStreamEvent,
    StreamStarted,
    ThinkingDelta,
    ToolCallStarted,
)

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


@pytest.mark.parametrize(
    ("adapter", "model", "thinking", "source_meta", "expected_reasoning"),
    [
        pytest.param(
            OpenAIChatAdapter(),
            "target-model",
            {"type": "thinking", "text": "Need the tool first."},
            {"provider": "anthropic", "model": "claude-sonnet-4-6"},
            {},
            id="openai-chat-other-provider",
        ),
        pytest.param(
            OpenRouterAdapter(),
            "openai/gpt-5.6",
            {
                "type": "thinking",
                "text": "Need the tool first.",
                "meta": {
                    "native": {
                        "reasoning_field": "reasoning",
                        "reasoning_details": [
                            {"type": "reasoning.text", "text": "Need the tool first.", "signature": "sig", "index": 0}
                        ],
                    }
                },
            },
            {"provider": "openrouter", "model": "anthropic/claude-sonnet-4.6"},
            {},
            id="openrouter-other-model",
        ),
        pytest.param(
            DeepSeekAdapter(),
            "deepseek-flash",
            {"type": "thinking", "text": "Need the tool first."},
            {"provider": "anthropic", "model": "claude-sonnet-4-6"},
            {"reasoning_content": ""},
            id="deepseek-other-provider",
        ),
    ],
)
async def test_chat_adapters_drop_thinking_from_other_models(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIChatAdapter,
    model: str,
    thinking: dict[str, Any],
    source_meta: dict[str, Any],
    expected_reasoning: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(
            model=model,
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        thinking,
                        {"type": "text", "text": "I will inspect the file."},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {}},
                    ],
                    "meta": source_meta,
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "output": "done", "is_error": False}],
                },
            ],
        ),
    )

    assert sent["messages"] == [
        {
            "role": "assistant",
            "content": "I will inspect the file.",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
            **expected_reasoning,
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "done"},
    ]


async def test_openrouter_merges_streamed_reasoning_details_and_replays_them_to_the_same_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = OpenRouterAdapter()

    def _chunk(detail: dict[str, Any], *, reasoning: str | None, content: str | None = None) -> _Obj:
        delta = _Obj(reasoning=reasoning, reasoning_details=[detail], content=content, tool_calls=[])
        return _Obj(id="response-1", usage=None, choices=[_Obj(finish_reason=None, delta=delta)])

    # Anthropic reasoning arrives as text pieces of one entry, then its signature, then a second
    # signed block with the same index (a signature closes its block), then an encrypted entry.
    chunks = [
        _chunk(
            {"type": "reasoning.text", "text": "Let me", "format": "anthropic-claude-v1", "index": 0},
            reasoning="Let me",
        ),
        _chunk(
            {"type": "reasoning.text", "text": " think", "format": "anthropic-claude-v1", "index": 0},
            reasoning=" think",
        ),
        _chunk(
            {"type": "reasoning.text", "text": None, "signature": "sig", "format": "anthropic-claude-v1", "index": 0},
            reasoning=None,
        ),
        _chunk(
            {
                "type": "reasoning.text",
                "text": " more",
                "signature": "sig2",
                "format": "anthropic-claude-v1",
                "index": 0,
            },
            reasoning=" more",
        ),
        _chunk(
            {"type": "reasoning.encrypted", "data": "encrypted", "format": "anthropic-claude-v1", "index": 1},
            reasoning=None,
            content="answer",
        ),
    ]
    first_events, _ = await _stream_turn(
        monkeypatch, adapter, _request(model="anthropic/claude-sonnet-4.6"), chunks=chunks
    )
    stored_message = _final_message(first_events)
    assert [block["text"] for block in stored_message["content"] if block["type"] == "thinking"] == [
        "Let me think more"
    ]

    _, second_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(
            model="anthropic/claude-sonnet-4.6",
            messages=[stored_message, {"role": "user", "content": [{"type": "text", "text": "continue"}]}],
        ),
    )

    assert second_sent["messages"][0] == {
        "role": "assistant",
        "content": "answer",
        "reasoning_details": [
            {
                "type": "reasoning.text",
                "text": "Let me think",
                "signature": "sig",
                "format": "anthropic-claude-v1",
                "index": 0,
            },
            {
                "type": "reasoning.text",
                "text": " more",
                "signature": "sig2",
                "format": "anthropic-claude-v1",
                "index": 0,
            },
            {"type": "reasoning.encrypted", "data": "encrypted", "format": "anthropic-claude-v1", "index": 1},
        ],
    }


@pytest.mark.parametrize(
    ("delta_fields", "expected_thinking", "expected_replay"),
    [
        pytest.param(
            {"reasoning_content": "Need to run tests."},
            ["Need to run tests."],
            {"reasoning_content": "Need to run tests."},
            id="reasoning-content",
        ),
        pytest.param({"reasoning": "think"}, ["think"], {"reasoning": "think"}, id="reasoning"),
        pytest.param({"reasoning_content": ""}, [], {}, id="empty-field-is-not-thinking"),
        pytest.param(
            {"reasoning_content": None, "reasoning": "abc"}, ["abc"], {"reasoning": "abc"}, id="skips-null-field"
        ),
        pytest.param(
            {"reasoning_content": "", "reasoning": "abc"}, ["abc"], {"reasoning": "abc"}, id="skips-empty-field"
        ),
        pytest.param(
            {"reasoning_content": "abc", "reasoning": "abc"},
            ["abc"],
            {"reasoning_content": "abc"},
            id="same-text-in-two-fields",
        ),
    ],
)
async def test_openai_chat_replays_reasoning_in_the_field_it_streamed_in(
    monkeypatch: pytest.MonkeyPatch,
    delta_fields: dict[str, str | None],
    expected_thinking: list[str],
    expected_replay: dict[str, str],
) -> None:
    adapter = OpenAIChatAdapter()
    chunks = [
        _Obj(
            id="response-1",
            model="resolved-model-version",
            usage=None,
            choices=[_Obj(finish_reason="stop", delta=_Obj(content="done", tool_calls=[], **delta_fields))],
        )
    ]

    first_events, _ = await _stream_turn(monkeypatch, adapter, _request(), chunks=chunks)
    stored_message = _final_message(first_events)
    assert [block["text"] for block in stored_message["content"] if block["type"] == "thinking"] == expected_thinking

    _, second_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(messages=[stored_message, {"role": "user", "content": [{"type": "text", "text": "continue"}]}]),
    )

    assert second_sent["messages"][0] == {"role": "assistant", "content": "done", **expected_replay}


async def test_openai_chat_does_not_send_an_assistant_message_with_only_thinking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenAIChatAdapter(),
        _request(
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "hi"}]},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "text": "Still thinking",
                            "meta": {"native": {"reasoning_field": "reasoning_content"}},
                        }
                    ],
                    "meta": {"provider": "openai_chat", "model": "test-model"},
                },
                {"role": "user", "content": [{"type": "text", "text": "continue"}]},
            ]
        ),
    )

    assert sent["messages"] == [{"role": "user", "content": "hi"}, {"role": "user", "content": "continue"}]


async def test_openai_chat_reports_the_start_of_its_tool_calls_once(monkeypatch: pytest.MonkeyPatch) -> None:
    def _chunk(**delta: Any) -> _Obj:
        fields = {"content": None, "tool_calls": None} | delta
        return _Obj(id="response-1", usage=None, choices=[_Obj(finish_reason=None, delta=_Obj(**fields))])

    def _tool_chunk(index: int, arguments: str) -> _Obj:
        function = _Obj(name="read", arguments=arguments)
        return _chunk(tool_calls=[_Obj(index=index, id=f"call_{index}", function=function)])

    chunks = [_chunk(reasoning_content="plan"), _tool_chunk(0, "{"), _tool_chunk(0, "}"), _tool_chunk(1, "{}")]
    events, _ = await _stream_turn(monkeypatch, OpenAIChatAdapter(), _request(), chunks=chunks)

    assert events[:-1] == [StreamStarted(), ThinkingDelta("plan"), ToolCallStarted()]


async def test_openai_chat_assembles_tool_calls_streamed_without_an_index(monkeypatch: pytest.MonkeyPatch) -> None:
    def _chunk(call_id: str | None, name: str | None, arguments: str, index: int | None = None) -> _Obj:
        fields = {"index": index} if index is not None else {}
        tool_call = _Obj(id=call_id, function=_Obj(name=name, arguments=arguments), **fields)
        delta = _Obj(content=None, tool_calls=[tool_call])
        return _Obj(id="response-1", usage=None, choices=[_Obj(finish_reason=None, delta=delta)])

    chunks = [
        _chunk("call_1", "read", '{"pa'),
        _chunk(None, None, 'th": "x.py"}'),
        _chunk("call_2", "bash", '{"command": '),
        # The index arrives only after the id.
        _chunk("call_2", None, '"ls"}', index=1),
    ]
    events, _ = await _stream_turn(monkeypatch, OpenAIChatAdapter(), _request(), chunks=chunks)

    assert _final_message(events)["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
        {"type": "tool_use", "id": "call_2", "name": "bash", "input": {"command": "ls"}},
    ]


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


async def test_deepseek_tool_turn_round_trips_calls_results_and_empty_reasoning_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = DeepSeekAdapter()

    def _tool_delta(index: int, call_id: str | None, name: str | None, arguments: str) -> _Obj:
        return _Obj(index=index, id=call_id, function=_Obj(name=name, arguments=arguments))

    def _chunk(*tool_calls: _Obj, finish_reason: str | None = None) -> _Obj:
        delta = _Obj(content=None, tool_calls=list(tool_calls))
        return _Obj(id="response-1", usage=None, choices=[_Obj(finish_reason=finish_reason, delta=delta)])

    # Each call's arguments arrive in pieces, keyed by index; only the first piece has the id and name.
    chunks = [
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
            "reasoning_content": "",
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "contents of x.py"},
        {"role": "tool", "tool_call_id": "call_2", "content": "x.py"},
        {"role": "user", "content": "use sqlite"},
    ]


@pytest.mark.parametrize(
    ("model", "expected_extra_body"),
    [
        pytest.param(
            "anthropic/claude-sonnet-4.6",
            {"session_id": "session-1", "cache_control": {"type": "ephemeral"}},
            id="anthropic",
        ),
        pytest.param(
            "~anthropic/claude-sonnet-latest",
            {"session_id": "session-1", "cache_control": {"type": "ephemeral"}},
            id="anthropic-latest-alias",
        ),
        pytest.param("openai/gpt-5.6", {"session_id": "session-1"}, id="non-anthropic"),
    ],
)
async def test_openrouter_sends_session_id_and_caches_anthropic_models(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    expected_extra_body: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        OpenRouterAdapter(),
        _request(model=model, session_id="session-1"),
    )

    assert sent["extra_body"] == expected_extra_body
