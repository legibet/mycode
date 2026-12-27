from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, override

import httpx2
import pytest

from mycode.providers import AnthropicAdapter, OpenAIChatAdapter, OpenAIResponsesAdapter
from mycode.providers.base import ProviderAdapter, ProviderRequest, ProviderStreamEvent

_PDF_B64 = "JVBERi0xLjcKMSAwIG9iago8PD4+CmVuZG9iagp0cmFpbGVyCjw8Pj4KJSVFT0YK"


class _StubAdapter(ProviderAdapter):
    provider_id = "test"
    label = "Test"

    @override
    def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        del request
        raise NotImplementedError


def _request(**overrides: Any) -> ProviderRequest:
    base = ProviderRequest(
        provider="test",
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


@pytest.mark.parametrize(
    ("adapter", "client_path"),
    [
        pytest.param(OpenAIResponsesAdapter(), "openai.AsyncOpenAI", id="openai-responses"),
        pytest.param(OpenAIChatAdapter(), "openai.AsyncOpenAI", id="openai-chat"),
        pytest.param(AnthropicAdapter(), "anthropic.AsyncAnthropic", id="anthropic"),
    ],
)
async def test_provider_clients_preserve_timeout_and_disable_sdk_retries(
    monkeypatch: pytest.MonkeyPatch,
    adapter: OpenAIResponsesAdapter | OpenAIChatAdapter | AnthropicAdapter,
    client_path: str,
) -> None:
    class _Captured(Exception):
        pass

    captured: dict[str, Any] = {}

    def _capture_client(**kwargs: Any) -> Any:
        captured.update(kwargs)
        raise _Captured

    monkeypatch.setattr(client_path, _capture_client)

    with pytest.raises(_Captured):
        async for _ in adapter.stream_turn(_request(request_timeout=37.5)):
            pass

    timeout = captured["timeout"]
    assert isinstance(timeout, httpx2.Timeout)
    assert timeout.as_dict() == {"connect": 5.0, "read": 37.5, "write": 37.5, "pool": 37.5}
    assert captured["max_retries"] == 0


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need to inspect the file first."},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
                    ],
                    "meta": {"provider": "test", "model": "test-model"},
                }
            ],
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "text": "Need to inspect the file first."},
                        {"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}},
                    ],
                    "meta": {"provider": "test", "model": "test-model"},
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_1",
                            "output": "error: tool call was interrupted",
                            "is_error": True,
                        }
                    ],
                },
            ],
            id="closes-interrupted-tool-loop",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "thinking", "text": "partial"}],
                    "meta": {"provider": "test", "model": "test-model", "stop_reason": "cancelled"},
                },
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            ],
            [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            id="drops-cancelled-assistant-turn",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "refused output"}],
                    "meta": {
                        "provider": "anthropic",
                        "model": "claude-sonnet-5",
                        "stop_reason": "error",
                        "native": {"stop_details": {"type": "refusal", "explanation": "Policy refusal."}},
                    },
                },
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            ],
            [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            id="drops-error-assistant-turn",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "thinking", "text": "partial"}],
                    "meta": {"provider": "other", "model": "other-model"},
                },
                {"role": "user", "content": [{"type": "text", "text": "hello"}]},
            ],
            [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            id="drops-foreign-assistant-turn-with-only-thinking",
        ),
        pytest.param(
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_1", "output": "first", "is_error": False},
                        {"type": "tool_result", "tool_use_id": "call_1", "output": "duplicate", "is_error": False},
                        {"type": "tool_result", "tool_use_id": "call_2", "output": "orphan", "is_error": False},
                    ],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}}],
                },
            ],
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.py"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_1", "output": "first", "is_error": False},
                    ],
                },
            ],
            id="drops-duplicate-and-orphan-tool-records",
        ),
        pytest.param(
            [
                {"role": "assistant", "content": [{"type": "text", "text": "first"}]},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "missing", "output": "orphan", "is_error": False}
                    ],
                },
                {"role": "assistant", "content": [{"type": "text", "text": "second"}]},
            ],
            [
                {"role": "assistant", "content": [{"type": "text", "text": "first"}]},
                {"role": "user", "content": [{"type": "text", "text": "[User turn omitted during replay]"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "second"}]},
            ],
            id="keeps-placeholder-user-turn",
        ),
    ],
)
def test_prepare_messages_repairs_replay_transcript(
    messages: list[Any],
    expected: list[Any],
) -> None:
    assert _StubAdapter().prepare_messages(_request(messages=messages)) == expected


@pytest.mark.parametrize(
    ("supports_image_input", "supports_pdf_input", "messages", "expected"),
    [
        pytest.param(
            True,
            False,
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "check this"},
                        {
                            "type": "document",
                            "data": _PDF_B64,
                            "mime_type": "application/pdf",
                            "name": 'report <"draft">.pdf',
                        },
                    ],
                }
            ],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "check this"},
                        {
                            "type": "text",
                            "text": (
                                '<file name="report &lt;&quot;draft&quot;&gt;.pdf"'
                                ' media_type="application/pdf" kind="document">'
                                "Current model does not support PDF input.</file>"
                            ),
                            "meta": {"attachment": True},
                        },
                    ],
                }
            ],
            id="downgrades-pdf-and-escapes-name",
        ),
        pytest.param(
            False,
            True,
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.png"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe this"},
                        {"type": "image", "data": "abc", "mime_type": "image/png"},
                        {
                            "type": "image",
                            "data": "abc",
                            "mime_type": 'image/"png"',
                            "name": 'logo"<v2>.png',
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_1",
                            "output": "Read image file [image/png]",
                            "content": [
                                {"type": "text", "text": "Read image file [image/png]"},
                                {"type": "image", "data": "abc", "mime_type": "image/png"},
                            ],
                            "is_error": False,
                        },
                    ],
                },
            ],
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "read", "input": {"path": "x.png"}}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "describe this"},
                        {
                            "type": "text",
                            "text": (
                                '<file name="attached-image" media_type="image/png" kind="image">'
                                "Current model does not support image input.</file>"
                            ),
                            "meta": {"attachment": True},
                        },
                        {
                            "type": "text",
                            "text": (
                                '<file name="logo&quot;&lt;v2&gt;.png" media_type="image/&quot;png&quot;" kind="image">'
                                "Current model does not support image input.</file>"
                            ),
                            "meta": {"attachment": True},
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_1",
                            "output": "Read image file [image/png]",
                            "content": [{"type": "text", "text": "Read image file [image/png]"}],
                            "is_error": False,
                        },
                    ],
                },
            ],
            id="downgrades-images-escapes-attributes-and-filters-tool-results",
        ),
    ],
)
def test_prepare_messages_downgrades_unsupported_media(
    supports_image_input: bool,
    supports_pdf_input: bool,
    messages: list[Any],
    expected: list[Any],
) -> None:
    prepared = _StubAdapter().prepare_messages(
        _request(
            messages=messages,
            supports_image_input=supports_image_input,
            supports_pdf_input=supports_pdf_input,
        )
    )

    assert prepared == expected
