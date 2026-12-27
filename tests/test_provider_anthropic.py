from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from anthropic import APIStatusError as AnthropicAPIStatusError

from mycode.messages import ConversationMessage
from mycode.providers import AnthropicAdapter, MiniMaxAdapter, MoonshotAIAdapter
from mycode.providers.anthropic_like import AnthropicLikeAdapter
from mycode.providers.base import MessageDone, ProviderError, ProviderRequest, ProviderStreamEvent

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
    def __init__(self, events: list[Any], *, final_message: Any) -> None:
        self._events = events
        self._final_message = final_message

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in self._events:
            yield event

    async def get_final_message(self) -> Any:
        return self._final_message


def _request(**overrides: Any) -> ProviderRequest:
    base = ProviderRequest(
        provider="anthropic",
        model="claude-sonnet-5",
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


def _default_response(model: str) -> _Obj:
    return _Obj(
        id="msg_1",
        model=model,
        stop_reason="end_turn",
        stop_sequence=None,
        service_tier=None,
        usage=_Obj(input_tokens=10, output_tokens=5),
        content=[_Obj(type="text", text="done", citations=None)],
    )


async def _stream_turn(
    monkeypatch: pytest.MonkeyPatch,
    adapter: AnthropicLikeAdapter,
    request: ProviderRequest,
    *,
    events: list[Any] | None = None,
    final_message: Any = None,
    error: Exception | None = None,
) -> tuple[list[ProviderStreamEvent], dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    class _FakeMessages:
        def stream(self, **kwargs: Any) -> _FakeStream:
            captured.append(kwargs)
            if error is not None:
                raise error
            return _FakeStream(events or [], final_message=final_message or _default_response(request.model))

    class _FakeClient:
        messages = _FakeMessages()

        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("anthropic.AsyncAnthropic", lambda **_kwargs: _FakeClient())
    streamed = [event async for event in adapter.stream_turn(request)]
    assert len(captured) == 1
    return streamed, captured[0]


async def test_anthropic_serializes_user_image_and_pdf_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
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
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG_B64}},
                {
                    "type": "document",
                    "source": {"type": "base64", "media_type": "application/pdf", "data": _PDF_B64},
                },
            ],
        }
    ]


async def test_anthropic_serializes_image_tool_result_content(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            model="claude-sonnet-4-6",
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
            ],
        ),
    )

    assert sent["messages"][1]["content"][0]["content"] == [
        {"type": "text", "text": "Read image file [image/png]"},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _PNG_B64}},
    ]


async def test_anthropic_normalizes_conflicting_tool_ids_without_collisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            model="claude-sonnet-4-6",
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "a/b", "name": "read", "input": {"path": "x.py"}},
                        {"type": "tool_use", "id": "a|b", "name": "write", "input": {"path": "y.py"}},
                    ],
                    "meta": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "a/b", "output": "done a", "is_error": False},
                        {"type": "tool_result", "tool_use_id": "a|b", "output": "done b", "is_error": False},
                    ],
                },
            ],
        ),
    )

    first_id = sent["messages"][0]["content"][0]["id"]
    second_id = sent["messages"][0]["content"][1]["id"]
    assert first_id != second_id
    assert first_id.startswith("a_b_")
    assert second_id.startswith("a_b_")
    assert sent["messages"] == [
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": first_id, "name": "read", "input": {"path": "x.py"}},
                {"type": "tool_use", "id": second_id, "name": "write", "input": {"path": "y.py"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": first_id,
                    "content": [{"type": "text", "text": "done a"}],
                    "is_error": False,
                },
                {
                    "type": "tool_result",
                    "tool_use_id": second_id,
                    "content": [{"type": "text", "text": "done b"}],
                    "is_error": False,
                },
            ],
        },
    ]


async def test_anthropic_drops_same_model_thinking_without_native_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_thinking = {"type": "thinking", "thinking": "think", "signature": "sig_1"}
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            model="claude-sonnet-4-6",
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "think", "meta": {"native": {"anthropic_block": native_thinking}}},
                        {"type": "thinking", "text": "no native payload"},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {}},
                    ],
                    "meta": {"provider": "anthropic", "model": "claude-sonnet-4-6"},
                }
            ],
        ),
    )

    assert sent["messages"][0] == {
        "role": "assistant",
        "content": [
            native_thinking,
            {"type": "tool_use", "id": "call_1", "name": "read", "input": {}},
        ],
    }


@pytest.mark.parametrize(
    ("adapter", "model", "thinking_blocks", "expected_thinking_text", "expected_replayed"),
    [
        pytest.param(
            AnthropicAdapter(),
            "claude-sonnet-5",
            [
                _Obj(type="thinking", thinking="Think", signature="signature"),
                _Obj(type="redacted_thinking", data="encrypted"),
            ],
            "Think",
            [
                {"type": "thinking", "thinking": "Think", "signature": "signature"},
                {"type": "redacted_thinking", "data": "encrypted"},
            ],
            id="anthropic-signed-and-redacted",
        ),
        pytest.param(
            MoonshotAIAdapter(),
            "kimi-k2.7-code",
            [_Obj(type="thinking", thinking="Need the tool result first.")],
            "Need the tool result first.",
            [{"type": "thinking", "thinking": "Need the tool result first."}],
            id="moonshot-unsigned",
        ),
    ],
)
async def test_anthropic_like_preserves_native_thinking_across_tool_turns(
    monkeypatch: pytest.MonkeyPatch,
    adapter: AnthropicLikeAdapter,
    model: str,
    thinking_blocks: list[_Obj],
    expected_thinking_text: str,
    expected_replayed: list[dict[str, Any]],
) -> None:
    first_response = _Obj(
        id="msg_1",
        model=f"{model}-20260701",
        stop_reason="tool_use",
        stop_sequence=None,
        service_tier=None,
        usage=_Obj(input_tokens=10, output_tokens=5),
        content=[*thinking_blocks, _Obj(type="tool_use", id="call_1", name="read", input={})],
    )
    first_events, _ = await _stream_turn(
        monkeypatch,
        adapter,
        _request(model=model),
        final_message=first_response,
    )
    stored_message = _final_message(first_events)
    assert stored_message["meta"]["stop_reason"] == "tool_use"
    first_block = stored_message["content"][0]
    assert first_block["type"] == "thinking"
    assert first_block["text"] == expected_thinking_text

    second_events, second_sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(
            model=model,
            messages=[
                stored_message,
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "output": "done", "is_error": False}],
                },
            ],
        ),
    )

    assert _final_message(second_events)["meta"]["stop_reason"] == "stop"
    assert second_sent["messages"][0] == {
        "role": "assistant",
        "content": [*expected_replayed, {"type": "tool_use", "id": "call_1", "name": "read", "input": {}}],
    }


@pytest.mark.parametrize(
    ("thinking", "source_meta"),
    [
        pytest.param(
            {"type": "thinking", "text": "Need the tool result first."},
            {"provider": "openai", "model": "gpt-5.6"},
            id="other-provider",
        ),
        pytest.param(
            {
                "type": "thinking",
                "text": "Need the tool result first.",
                "meta": {
                    "native": {
                        "anthropic_block": {
                            "type": "thinking",
                            "thinking": "Need the tool result first.",
                            "signature": "old-signature",
                        }
                    }
                },
            },
            {"provider": "anthropic", "model": "claude-sonnet-4-6"},
            id="same-provider-other-model",
        ),
    ],
)
async def test_anthropic_drops_thinking_from_other_models(
    monkeypatch: pytest.MonkeyPatch,
    thinking: dict[str, Any],
    source_meta: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            model="claude-sonnet-5",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "Inspect x.py"}]},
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

    assert sent["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "I will inspect the file."},
            {"type": "tool_use", "id": "call_1", "name": "read", "input": {}},
        ],
    }


async def test_anthropic_sets_top_level_and_system_cache_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            system="You are helpful.",
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "first user message"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "assistant reply"}]},
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "latest user message"},
                        {"type": "tool_result", "tool_use_id": "call_1", "output": "tool output", "is_error": False},
                    ],
                },
            ],
        ),
    )

    assert sent["cache_control"] == {"type": "ephemeral"}
    assert sent["system"] == [{"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in sent["messages"][0]["content"][0]
    assert "cache_control" not in sent["messages"][3]["content"][1]


@pytest.mark.parametrize(
    ("session_id", "expected_metadata"),
    [
        pytest.param("session-1", {"user_id": "session-1"}, id="with-session"),
        pytest.param(None, None, id="without-session"),
    ],
)
async def test_moonshot_sends_session_metadata_without_cache_control(
    monkeypatch: pytest.MonkeyPatch,
    session_id: str | None,
    expected_metadata: dict[str, str] | None,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        MoonshotAIAdapter(),
        _request(
            provider="moonshotai",
            model="kimi-k3.1-pro",
            session_id=session_id,
            system="You are helpful.",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        ),
    )

    assert "cache_control" not in sent
    assert sent["system"] == "You are helpful."
    assert "cache_control" not in sent["messages"][0]["content"][0]
    assert sent.get("metadata") == expected_metadata


async def test_minimax_omits_cache_control(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        MiniMaxAdapter(),
        _request(
            provider="minimax",
            model="MiniMax-M4",
            system="You are helpful.",
            messages=[{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
        ),
    )

    assert "cache_control" not in sent
    assert sent["system"] == "You are helpful."
    assert "cache_control" not in sent["messages"][0]["content"][0]


@pytest.mark.parametrize(
    ("adapter", "reasoning_effort", "expected_fields"),
    [
        pytest.param(
            AnthropicAdapter(),
            "vendor-specific",
            {"thinking": {"type": "adaptive", "display": "summarized"}, "output_config": {"effort": "vendor-specific"}},
            id="anthropic-with-effort",
        ),
        pytest.param(
            AnthropicAdapter(),
            None,
            {"thinking": {"type": "adaptive", "display": "summarized"}},
            id="anthropic-no-effort",
        ),
        pytest.param(
            MoonshotAIAdapter(),
            "vendor-specific",
            {"output_config": {"effort": "vendor-specific"}},
            id="moonshot-with-effort",
        ),
        pytest.param(MoonshotAIAdapter(), None, {}, id="moonshot-no-effort"),
        pytest.param(
            MiniMaxAdapter(),
            "vendor-specific",
            {"output_config": {"effort": "vendor-specific"}},
            id="minimax-with-effort",
        ),
        pytest.param(MiniMaxAdapter(), None, {}, id="minimax-no-effort"),
    ],
)
async def test_anthropic_like_adapters_set_thinking_and_reasoning_effort(
    monkeypatch: pytest.MonkeyPatch,
    adapter: AnthropicLikeAdapter,
    reasoning_effort: str | None,
    expected_fields: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        adapter,
        _request(model="unlisted-model", reasoning_effort=reasoning_effort),
    )

    assert {key: sent[key] for key in ("thinking", "output_config") if key in sent} == expected_fields


@pytest.mark.parametrize(
    ("model", "binds"),
    [
        ("claude-fable-5-2", True),
        ("claude-fable-5-1", True),
        ("claude-fable-5", False),
        ("claude-opus-5-5", True),
        ("claude-haiku-5-5-20261001", True),
        ("claude-opus-5", False),
        ("claude-haiku-4-5-20251001", False),
    ],
)
async def test_anthropic_drops_thinking_that_fails_the_prefix_check_on_models_with_preserved_thinking(
    monkeypatch: pytest.MonkeyPatch, model: str, binds: bool
) -> None:
    _, sent = await _stream_turn(monkeypatch, AnthropicAdapter(), _request(model=model))

    assert ("block_binding" in sent["thinking"]) is binds
    if binds:
        assert sent["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
        assert sent["extra_headers"] == {"anthropic-beta": "thinking-binding-controls-2026-08-01"}
    else:
        assert "extra_headers" not in sent


async def test_anthropic_compatible_providers_never_bind_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(monkeypatch, MoonshotAIAdapter(), _request(model="claude-opus-5-5"))

    assert "thinking" not in sent
    assert "extra_headers" not in sent


@pytest.mark.parametrize(
    ("error_type", "retryable"),
    [("overloaded_error", True), ("invalid_request_error", False)],
)
async def test_anthropic_classifies_stream_failures(
    monkeypatch: pytest.MonkeyPatch,
    error_type: str,
    retryable: bool,
) -> None:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx2.Response(200, request=request)
    sdk_error = AnthropicAPIStatusError(
        "stream failed",
        response=response,
        body={"error": {"type": error_type}},
    )

    with pytest.raises(ProviderError) as caught:
        await _stream_turn(monkeypatch, AnthropicAdapter(), _request(), error=sdk_error)

    assert caught.value.reason == "provider_error"
    assert caught.value.retryable is retryable
    assert caught.value.status_code is None
    assert str(caught.value) == "stream failed"


@pytest.mark.parametrize(
    ("adapter", "model", "usage", "expected_usage"),
    [
        pytest.param(
            AnthropicAdapter(),
            "claude-sonnet-4-5",
            _Obj(
                input_tokens=1_000,
                cache_creation_input_tokens=200,
                cache_read_input_tokens=10_000,
                output_tokens=900,
                output_tokens_details=_Obj(thinking_tokens=600),
            ),
            {
                "total_tokens": 12_100,
                "input_tokens": 11_200,
                "cache_read_tokens": 10_000,
                "cache_write_tokens": 200,
                "output_tokens": 900,
                "reasoning_tokens": 600,
            },
            id="complete-usage-sums-base-and-cache-input",
        ),
        pytest.param(
            MoonshotAIAdapter(),
            "kimi-latest",
            _Obj(input_tokens=100, output_tokens=5),
            {"output_tokens": 5},
            id="missing-cache-fields-leave-input-unknown",
        ),
    ],
)
async def test_anthropic_like_normalizes_usage_details(
    monkeypatch: pytest.MonkeyPatch,
    adapter: AnthropicLikeAdapter,
    model: str,
    usage: _Obj,
    expected_usage: dict[str, int],
) -> None:
    events, _ = await _stream_turn(
        monkeypatch,
        adapter,
        _request(model=model),
        final_message=_Obj(
            id="msg_1",
            model=model,
            stop_reason="end_turn",
            content=[_Obj(type="text", text="hi", citations=None)],
            usage=usage,
        ),
    )

    meta = _final_message(events)["meta"]
    assert meta["usage"] == expected_usage
    assert "native" not in meta


@pytest.mark.parametrize(
    ("raw_stop_reason", "expected_stop_reason"),
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("tool_use", "tool_use"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("refusal", "error"),
        ("schema_enforcement_failed", "error"),
        ("pause_turn", "unknown"),
        (None, "unknown"),
    ],
)
async def test_anthropic_normalizes_stop_reasons(
    monkeypatch: pytest.MonkeyPatch,
    raw_stop_reason: str | None,
    expected_stop_reason: str,
) -> None:
    events, _ = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(),
        final_message=_Obj(
            id="msg_1",
            model="claude-sonnet-5",
            stop_reason=raw_stop_reason,
            content=[_Obj(type="text", text="partial", citations=None)],
            usage=_Obj(input_tokens=10, output_tokens=5),
        ),
    )

    assert _final_message(events)["meta"]["stop_reason"] == expected_stop_reason


@pytest.mark.parametrize(
    ("raw_stop_reason", "stop_details", "expected_stop_details"),
    [
        pytest.param(
            "refusal",
            _Obj(type="refusal", category="cyber", explanation="Cannot assist with this request."),
            {"type": "refusal", "category": "cyber", "explanation": "Cannot assist with this request."},
            id="refusal-sdk-model",
        ),
        pytest.param(
            "schema_enforcement_failed",
            _Obj(
                type="schema_enforcement_failed",
                explanation="Output failed JSON schema validation.",
                schema_path="$.result",
            ),
            {
                "type": "schema_enforcement_failed",
                "explanation": "Output failed JSON schema validation.",
                "schema_path": "$.result",
            },
            id="schema-enforcement-union-model",
        ),
        pytest.param(
            "refusal",
            {"type": "refusal", "explanation": "Blocked by policy."},
            {"type": "refusal", "explanation": "Blocked by policy."},
            id="plain-dict-stop-details",
        ),
        pytest.param("refusal", None, None, id="none-stop-details"),
        pytest.param("schema_enforcement_failed", {}, None, id="empty-dict-stop-details"),
    ],
)
async def test_anthropic_captures_stop_details_in_native_meta(
    monkeypatch: pytest.MonkeyPatch,
    raw_stop_reason: str,
    stop_details: Any,
    expected_stop_details: dict[str, Any] | None,
) -> None:
    events, _ = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(),
        final_message=_Obj(
            id="msg_1",
            model="claude-sonnet-5",
            stop_reason=raw_stop_reason,
            stop_details=stop_details,
            content=[],
            usage=_Obj(input_tokens=10, output_tokens=5),
        ),
    )

    meta = _final_message(events)["meta"]
    assert meta["stop_reason"] == "error"
    if expected_stop_details is None:
        assert "native" not in meta
    else:
        assert meta["native"]["stop_details"] == expected_stop_details


@pytest.mark.parametrize("raw_stop_reason", ["refusal", "schema_enforcement_failed"])
async def test_anthropic_omits_refused_and_schema_failed_turns_from_replay(
    monkeypatch: pytest.MonkeyPatch,
    raw_stop_reason: str,
) -> None:
    first_events, _ = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(),
        final_message=_Obj(
            id="msg_1",
            model="claude-sonnet-5",
            stop_reason=raw_stop_reason,
            stop_details=_Obj(type=raw_stop_reason, explanation="Turn rejected."),
            content=[_Obj(type="text", text="partial refusal text", citations=None)],
            usage=_Obj(input_tokens=10, output_tokens=5),
        ),
    )
    failed_message = _final_message(first_events)
    assert failed_message["meta"]["stop_reason"] == "error"

    _, sent = await _stream_turn(
        monkeypatch,
        AnthropicAdapter(),
        _request(
            messages=[
                {"role": "user", "content": [{"type": "text", "text": "first prompt"}]},
                failed_message,
                {"role": "user", "content": [{"type": "text", "text": "retry prompt"}]},
            ]
        ),
    )

    assert sent["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "first prompt"}]},
        {"role": "user", "content": [{"type": "text", "text": "retry prompt"}]},
    ]
