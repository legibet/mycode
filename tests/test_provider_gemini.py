from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from google.genai import types

from mycode.messages import ConversationMessage
from mycode.providers import GoogleGeminiAdapter, GoogleVertexAdapter
from mycode.providers.base import MessageDone, ProviderRequest, ProviderStreamEvent

_PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+j1X8AAAAASUVORK5CYII="
_PDF_B64 = "JVBERi0xLjcKMSAwIG9iago8PD4+CmVuZG9iagp0cmFpbGVyCjw8Pj4KJSVFT0YK"


class _FakeStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self._chunks:
            yield chunk


class _FakeAioClient:
    def __init__(self, chunks: list[Any], *, request_calls: list[dict[str, Any]]) -> None:
        self._chunks = chunks
        self._request_calls = request_calls
        self.async_closed = False
        self.models = self

    async def __aenter__(self) -> _FakeAioClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.async_closed = True

    async def generate_content_stream(self, **kwargs: Any) -> _FakeStream:
        self._request_calls.append(kwargs)
        return _FakeStream(self._chunks)


class _FakeClient:
    def __init__(self, chunks: list[Any], *, request_calls: list[dict[str, Any]]) -> None:
        self.sync_closed = False
        self.aio = _FakeAioClient(chunks, request_calls=request_calls)

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.sync_closed = True


def _request(**overrides: Any) -> ProviderRequest:
    base = ProviderRequest(
        provider="google",
        model="gemini-3-flash-preview",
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


async def _capture_client_turn(
    monkeypatch: pytest.MonkeyPatch,
    adapter: GoogleGeminiAdapter,
    request: ProviderRequest,
    *,
    chunks: list[Any] | None = None,
) -> tuple[list[ProviderStreamEvent], dict[str, Any], dict[str, Any], _FakeClient]:
    client_calls: list[dict[str, Any]] = []
    request_calls: list[dict[str, Any]] = []
    created_clients: list[_FakeClient] = []

    def _create_client(**kwargs: Any) -> _FakeClient:
        client_calls.append(kwargs)
        client = _FakeClient(chunks or [], request_calls=request_calls)
        created_clients.append(client)
        return client

    monkeypatch.setattr("google.genai.Client", _create_client)
    events = [event async for event in adapter.stream_turn(request)]
    assert len(client_calls) == 1
    assert len(request_calls) == 1
    return events, request_calls[0], client_calls[0], created_clients[0]


async def _stream_turn(
    monkeypatch: pytest.MonkeyPatch,
    adapter: GoogleGeminiAdapter,
    request: ProviderRequest,
    *,
    chunks: list[Any] | None = None,
) -> tuple[list[ProviderStreamEvent], dict[str, Any]]:
    events, sent, _, _ = await _capture_client_turn(monkeypatch, adapter, request, chunks=chunks)
    return events, sent


async def test_google_gemini_serializes_user_image_and_pdf_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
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

    assert sent["contents"] == [
        {
            "role": "user",
            "parts": [
                {"text": "review"},
                {"inline_data": {"mime_type": "image/png", "data": _PNG_B64}},
                {"inline_data": {"mime_type": "application/pdf", "data": _PDF_B64}},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("request_key", "cloud_key", "project", "location", "expected"),
    [
        ("request-key", None, None, None, ("request-key", None, None)),
        (None, "cloud-key", None, None, ("cloud-key", None, None)),
        (None, None, "my-project", None, (None, "my-project", None)),
        (None, "cloud-key", "my-project", "us-central1", ("cloud-key", "my-project", "us-central1")),
    ],
)
async def test_google_vertex_passes_resolved_auth_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
    request_key: str | None,
    cloud_key: str | None,
    project: str | None,
    location: str | None,
    expected: tuple[str | None, str | None, str | None],
) -> None:
    # A Gemini Developer API key in the environment must never reach Agent Platform.
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-leak")
    for env_name, value in (
        ("GOOGLE_CLOUD_API_KEY", cloud_key),
        ("GOOGLE_CLOUD_PROJECT", project),
        ("GOOGLE_CLOUD_LOCATION", location),
    ):
        if value:
            monkeypatch.setenv(env_name, value)
        else:
            monkeypatch.delenv(env_name, raising=False)

    _, _, client_kwargs, _ = await _capture_client_turn(
        monkeypatch,
        GoogleVertexAdapter(),
        _request(api_key=request_key),
    )

    assert client_kwargs["enterprise"] is True
    assert (client_kwargs["api_key"], client_kwargs["project"], client_kwargs["location"]) == expected


async def test_google_vertex_requires_an_api_key_or_project(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_name in ("GOOGLE_CLOUD_API_KEY", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION"):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "must-not-leak")
    called = False

    def _unexpected_client(**_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("google.genai.Client must not be constructed without Vertex auth")

    monkeypatch.setattr("google.genai.Client", _unexpected_client)

    with pytest.raises(ValueError, match="GOOGLE_CLOUD_API_KEY.*GOOGLE_CLOUD_PROJECT"):
        async for _ in GoogleVertexAdapter().stream_turn(_request(api_key=None)):
            pass

    assert not called


@pytest.mark.parametrize(
    ("api_base", "expected_base_url"),
    [(None, None), ("https://gateway.example/vertex/", "https://gateway.example/vertex")],
)
async def test_google_vertex_leaves_url_construction_to_the_sdk(
    monkeypatch: pytest.MonkeyPatch,
    api_base: str | None,
    expected_base_url: str | None,
) -> None:
    monkeypatch.setenv("GOOGLE_CLOUD_API_KEY", "cloud-key")

    _, _, client_kwargs, _ = await _capture_client_turn(
        monkeypatch,
        GoogleVertexAdapter(),
        _request(api_key=None, api_base=api_base),
    )

    http_options = client_kwargs["http_options"]
    assert http_options.base_url == expected_base_url
    # The google adapter's v1beta default is Developer-API specific.
    assert http_options.api_version is None


@pytest.mark.parametrize(
    ("api_base", "expected_url"),
    [
        (None, "https://generativelanguage.googleapis.com/v1beta/models/m:streamGenerateContent?alt=sse"),
        ("https://gateway.example", "https://gateway.example/v1beta/models/m:streamGenerateContent?alt=sse"),
        ("https://gateway.example/v1beta/", "https://gateway.example/v1beta/models/m:streamGenerateContent?alt=sse"),
        ("https://gateway.example/v1", "https://gateway.example/v1/models/m:streamGenerateContent?alt=sse"),
    ],
)
async def test_google_gemini_appends_an_api_version_only_when_the_base_url_has_none(
    monkeypatch: pytest.MonkeyPatch,
    api_base: str | None,
    expected_url: str,
) -> None:
    from google import genai

    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI", raising=False)
    monkeypatch.delenv("GOOGLE_GENAI_USE_ENTERPRISE", raising=False)

    requested_urls: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requested_urls.append(str(request.url))
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"",
            request=request,
        )

    real_client_cls = genai.Client
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as http_client:

        def _client_with_mock_transport(**kwargs: Any) -> Any:
            http_options = kwargs["http_options"].model_copy(update={"httpx_async_client": http_client})
            return real_client_cls(**{**kwargs, "http_options": http_options})

        monkeypatch.setattr(genai, "Client", _client_with_mock_transport)

        _ = [
            event
            async for event in GoogleGeminiAdapter().stream_turn(
                _request(
                    model="m",
                    api_base=api_base,
                    messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                )
            )
        ]

    assert requested_urls == [expected_url]


@pytest.mark.parametrize(
    "adapter",
    [
        pytest.param(GoogleGeminiAdapter(), id="gemini"),
        pytest.param(GoogleVertexAdapter(), id="vertex"),
    ],
)
async def test_google_closes_sdk_clients_with_agent_owned_timeout_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    adapter: GoogleGeminiAdapter,
) -> None:
    _, _, client_kwargs, client = await _capture_client_turn(
        monkeypatch,
        adapter,
        _request(request_timeout=37.5),
    )

    http_options = client_kwargs["http_options"]
    assert http_options.timeout == 37_500
    assert http_options.retry_options.attempts == 1
    assert http_options.httpx_client is None
    assert http_options.httpx_async_client is None
    assert client.sync_closed is True
    assert client.aio.async_closed is True


async def test_google_gemini_replays_foreign_thinking_as_plain_model_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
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

    assert sent["contents"] == [
        {"role": "user", "parts": [{"text": "double 21"}]},
        {
            "role": "model",
            "parts": [
                {"text": "Need the tool first."},
                {"text": "I will inspect the file."},
                {
                    "function_call": {"id": "call_1", "name": "read", "args": {"path": "x.py"}},
                    "thought_signature": "skip_thought_signature_validator",
                },
            ],
        },
        {
            "role": "user",
            "parts": [{"function_response": {"id": "call_1", "name": "read", "response": {"result": "42"}}}],
        },
    ]


async def test_google_gemini_replaces_native_signatures_after_model_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
        _request(
            model="gemini-3.6-flash",
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "text": "Need the tool result first.",
                            "meta": {
                                "native": {
                                    "part": {
                                        "text": "Need the tool result first.",
                                        "thought": True,
                                        "thought_signature": "old-thinking-signature",
                                    }
                                }
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "call_1",
                            "name": "read",
                            "input": {},
                            "meta": {
                                "native": {
                                    "part": {
                                        "function_call": {"id": "call_1", "name": "read", "args": {}},
                                        "thought_signature": "old-tool-signature",
                                    }
                                }
                            },
                        },
                    ],
                    "meta": {"provider": "google", "model": "gemini-3.1-pro-preview"},
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "output": "done", "is_error": False}],
                },
            ],
        ),
    )

    assert sent["contents"] == [
        {
            "role": "model",
            "parts": [
                {"text": "Need the tool result first."},
                {
                    "function_call": {"id": "call_1", "name": "read", "args": {}},
                    "thought_signature": "skip_thought_signature_validator",
                },
            ],
        },
        {
            "role": "user",
            "parts": [{"function_response": {"id": "call_1", "name": "read", "response": {"result": "done"}}}],
        },
    ]


async def test_google_gemini_replays_native_parts_for_same_model_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
        _request(
            messages=[
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "text": "Think",
                            "meta": {
                                "native": {
                                    "part": {
                                        "text": "Think",
                                        "thought": True,
                                        "thought_signature": "c2ln",
                                    }
                                }
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "call_1",
                            "name": "read",
                            "input": {"path": "x.py"},
                            "meta": {
                                "native": {
                                    "part": {
                                        "function_call": {"id": "call_1", "name": "read", "args": {"path": "x.py"}},
                                        "thought_signature": "c2ln",
                                    }
                                }
                            },
                        },
                    ],
                    "meta": {"provider": "google", "model": "gemini-3-flash-preview"},
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_1", "output": "file contents", "is_error": False}
                    ],
                },
            ]
        ),
    )

    assert sent["contents"] == [
        {
            "role": "model",
            "parts": [
                {"text": "Think", "thought": True, "thought_signature": "c2ln"},
                {
                    "function_call": {"id": "call_1", "name": "read", "args": {"path": "x.py"}},
                    "thought_signature": "c2ln",
                },
            ],
        },
        {
            "role": "user",
            "parts": [{"function_response": {"id": "call_1", "name": "read", "response": {"result": "file contents"}}}],
        },
    ]


@pytest.mark.parametrize(
    ("reasoning_effort", "expected_thinking_config"),
    [
        pytest.param(None, {"include_thoughts": True}, id="default-effort"),
        pytest.param("minimal", {"include_thoughts": True, "thinking_level": "MINIMAL"}, id="explicit-effort"),
    ],
)
async def test_google_gemini_sends_tools_and_thinking_config(
    monkeypatch: pytest.MonkeyPatch,
    reasoning_effort: str | None,
    expected_thinking_config: dict[str, Any],
) -> None:
    _, sent = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
        _request(
            system="You are helpful.",
            tools=[
                {
                    "name": "read",
                    "description": "Read a file.",
                    "input_schema": {
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"],
                    },
                }
            ],
            max_tokens=2048,
            reasoning_effort=reasoning_effort,
        ),
    )

    assert sent["config"].model_dump(mode="json", exclude_none=True) == {
        "system_instruction": "You are helpful.",
        "max_output_tokens": 2048,
        "tools": [
            {
                "function_declarations": [
                    {
                        "name": "read",
                        "description": "Read a file.",
                        "parameters_json_schema": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"],
                        },
                    }
                ]
            }
        ],
        "thinking_config": expected_thinking_config,
    }


async def test_gemini_normalizes_usage_details(monkeypatch: pytest.MonkeyPatch) -> None:
    chunks = [
        types.GenerateContentResponse(
            response_id="resp-1",
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=100,
                cached_content_token_count=40,
                candidates_token_count=20,
                thoughts_token_count=15,
                total_token_count=135,
            ),
            candidates=[types.Candidate(finish_reason=types.FinishReason.STOP, content=types.Content(parts=[]))],
        )
    ]

    events, _ = await _stream_turn(
        monkeypatch,
        GoogleGeminiAdapter(),
        _request(model="gemini-3.6-flash"),
        chunks=chunks,
    )

    meta = _final_message(events)["meta"]
    assert meta["stop_reason"] == "stop"
    # Output includes thoughts; the absent tool-use prompt count means zero.
    assert meta["usage"] == {
        "total_tokens": 135,
        "input_tokens": 100,
        "cache_read_tokens": 40,
        "output_tokens": 35,
        "reasoning_tokens": 15,
    }
