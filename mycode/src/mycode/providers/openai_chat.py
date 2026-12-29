"""Chat Completions adapters for OpenAI-compatible providers."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, override
from uuid import uuid4

import httpx2

from mycode.messages import (
    ContentBlock,
    ConversationMessage,
    StopReason,
    ThinkingBlock,
    assistant_message,
    text_block,
    thinking_block,
    tool_use_block,
)
from mycode.providers.base import (
    MessageDone,
    ProviderAdapter,
    ProviderRequest,
    ProviderStreamEvent,
    StreamStarted,
    TextDelta,
    ThinkingDelta,
    ToolCallStarted,
    dump_model,
    get_native_meta,
    native_block_meta,
    normalize_provider_error,
    parse_tool_call_input,
)
from mycode.tools import ToolDefinition
from mycode.usage import build_usage

# Assistant message fields that carry plain reasoning text, in the order the
# stream prefers them when an upstream sends more than one.
_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")


@dataclass
class _ChatToolCallState:
    """Accumulate one streamed tool call from chat-completions deltas."""

    index: int | None = None
    tool_id: str | None = None
    name: str = ""
    arguments_parts: list[str] = field(default_factory=list)


def _normalize_finish_reason(raw_reason: str | None) -> StopReason:
    reason = str(raw_reason or "").lower()
    if reason in {"length", "model_context_window_exceeded"}:
        return "length"
    if reason == "content_filter":
        return "error"
    if reason == "stop":
        return "stop"
    if reason in {"tool_calls", "function_call"}:
        return "tool_use"
    return "unknown"


class OpenAIChatAdapter(ProviderAdapter):
    """Base adapter for Chat Completions style providers."""

    provider_id = "openai_chat"
    label = "OpenAI Chat Completions"
    default_base_url = "https://api.openai.com/v1"
    auto_discoverable = False
    # Wire field for the canonical max_tokens: the total number of tokens the
    # model may generate for one response, reasoning included. Adapters for
    # endpoints that don't support max_completion_tokens override this with
    # the legacy "max_tokens"; generic endpoints do so per request via
    # ProviderRequest.legacy_max_tokens.
    max_tokens_field = "max_completion_tokens"

    @override
    async def stream_turn(self, request: ProviderRequest) -> AsyncIterator[ProviderStreamEvent]:
        from openai import APIError, AsyncOpenAI

        api_key = self.require_api_key(request.api_key)

        tool_calls: list[_ChatToolCallState] = []
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        thinking_native_meta: dict[str, Any] = {}
        response_id: str | None = None
        finish_reason: str | None = None
        usage: Any = None

        try:
            async with AsyncOpenAI(
                api_key=api_key,
                base_url=self.resolve_base_url(request.api_base),
                # connect stays at the SDK's 5s default; retries are owned by
                # the Agent runtime.
                timeout=httpx2.Timeout(request.request_timeout, connect=5.0),
                max_retries=0,
            ) as client:
                stream = await client.chat.completions.create(**self._build_request_payload(request), stream=True)
                async with stream:
                    started = False
                    async for chunk in stream:
                        if not started:
                            started = True
                            yield StreamStarted()
                        response_id = response_id or getattr(chunk, "id", None)

                        if getattr(chunk, "usage", None) is not None:
                            usage = chunk.usage

                        if not chunk.choices:
                            continue

                        choice = chunk.choices[0]
                        if choice.finish_reason:
                            finish_reason = choice.finish_reason

                        delta = choice.delta
                        reasoning_delta = self._consume_reasoning_delta(
                            thinking_parts,
                            thinking_native_meta,
                            delta,
                        )
                        if reasoning_delta:
                            yield ThinkingDelta(reasoning_delta)

                        if delta.content:
                            text_parts.append(delta.content)
                            yield TextDelta(delta.content)

                        if delta.tool_calls and not tool_calls:
                            yield ToolCallStarted()
                        for tool_call in delta.tool_calls or []:
                            state = _tool_call_state(tool_calls, tool_call)
                            if tool_call.id:
                                state.tool_id = tool_call.id
                            function = tool_call.function
                            if function is None:
                                continue
                            if function.name:
                                state.name = function.name
                            if function.arguments:
                                state.arguments_parts.append(function.arguments)
        except (APIError, httpx2.HTTPError) as exc:
            raise normalize_provider_error(exc, self.provider_id) from exc

        blocks: list[ContentBlock] = []
        if thinking_parts or thinking_native_meta:
            blocks.append(
                thinking_block(
                    "".join(thinking_parts),
                    meta=native_block_meta(thinking_native_meta),
                )
            )
        if text_parts:
            blocks.append(text_block("".join(text_parts)))

        for state in tool_calls:
            tool_input, invalid_meta = parse_tool_call_input("".join(state.arguments_parts))
            blocks.append(
                tool_use_block(
                    tool_id=state.tool_id or f"tool_call_{uuid4().hex}",
                    name=state.name,
                    input=tool_input,
                    meta=invalid_meta or None,
                )
            )

        raw_usage = dump_model(usage) or {}
        prompt_details = raw_usage.get("prompt_tokens_details") or {}
        completion_details = raw_usage.get("completion_tokens_details") or {}
        cache_read_tokens = prompt_details.get("cached_tokens")
        if cache_read_tokens is None:
            # DeepSeek reports cache hits as a top-level extension field.
            cache_read_tokens = raw_usage.get("prompt_cache_hit_tokens")

        final_message = assistant_message(
            blocks,
            provider=self.provider_id,
            model=request.model,
            provider_message_id=response_id,
            stop_reason=_normalize_finish_reason(finish_reason),
            usage=build_usage(
                total_tokens=raw_usage.get("total_tokens"),
                input_tokens=raw_usage.get("prompt_tokens"),
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=prompt_details.get("cache_write_tokens"),
                output_tokens=raw_usage.get("completion_tokens"),
                reasoning_tokens=completion_details.get("reasoning_tokens"),
            ),
            # Only OpenRouter's extension is known to be the charged USD total.
            cost=(
                {"total": float(raw_usage["cost"])}
                if self.provider_id == "openrouter" and raw_usage.get("cost") is not None
                else None
            ),
        )
        yield MessageDone(final_message)

    def _build_request_payload(self, request: ProviderRequest) -> dict[str, Any]:
        messages = []
        if request.system:
            messages.append({"role": "system", "content": request.system})
        for message in self.prepare_messages(request):
            messages.extend(self._serialize_message(message))

        max_tokens_field = "max_tokens" if request.legacy_max_tokens else self.max_tokens_field
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "tools": [self._serialize_tool(tool) for tool in request.tools] or None,
            "tool_choice": "auto" if request.tools else None,
            max_tokens_field: request.max_tokens,
            "stream_options": {"include_usage": True},
        }
        payload.update(self._build_provider_payload_overrides(request))
        return {key: value for key, value in payload.items() if value is not None}

    def _build_provider_payload_overrides(self, request: ProviderRequest) -> dict[str, Any]:
        return {"reasoning_effort": request.reasoning_effort} if request.reasoning_effort else {}

    def _serialize_tool(self, tool: ToolDefinition) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": tool["name"], "description": tool["description"], "parameters": tool["input_schema"]},
        }

    def _serialize_message(self, message: ConversationMessage) -> list[dict[str, Any]]:
        """Convert one canonical message into Chat Completions wire messages."""

        blocks = message["content"]
        texts = [block["text"] for block in blocks if block["type"] == "text" and block["text"]]

        if message["role"] == "user":
            payload_messages: list[dict[str, Any]] = []
            user_content: str | list[dict[str, Any]]
            if any(block["type"] in {"image", "document"} for block in blocks):
                user_content = [part for block in blocks if (part := _media_content_part(block)) is not None]
            else:
                user_content = "\n".join(texts)
            if user_content:
                payload_messages.append({"role": "user", "content": user_content})

            payload_messages.extend(
                {"role": "tool", "tool_call_id": block["tool_use_id"], "content": block["output"]}
                for block in blocks
                if block["type"] == "tool_result"
            )
            return payload_messages

        tool_use_blocks = [block for block in blocks if block["type"] == "tool_use"]
        # Endpoints reject an assistant message with neither content nor tool
        # calls, such as a reply cut off while it was still reasoning.
        if not texts and not tool_use_blocks:
            return []

        payload: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts)}
        if tool_use_blocks:
            payload["tool_calls"] = [
                {
                    "id": block["id"],
                    "type": "function",
                    "function": {"name": block["name"], "arguments": json.dumps(block["input"], ensure_ascii=False)},
                }
                for block in tool_use_blocks
            ]
        payload.update(self._serialize_reasoning([block for block in blocks if block["type"] == "thinking"]))
        return [payload]

    def _serialize_reasoning(self, thinking_blocks: list[ThinkingBlock]) -> dict[str, Any]:
        """Replay same-model reasoning in the field it streamed in.

        Thinking from other models never gets here; ``prepare_messages()`` drops it.
        """

        if not thinking_blocks:
            return {}
        native_meta = get_native_meta(thinking_blocks[0])
        if details := native_meta.get("reasoning_details"):
            return {"reasoning_details": details}
        if reasoning_field := native_meta.get("reasoning_field"):
            return {reasoning_field: _join_thinking(thinking_blocks)}
        return {}

    def _consume_reasoning_delta(
        self,
        thinking_parts: list[str],
        native_meta: dict[str, Any],
        delta: Any,
    ) -> str:
        """Collect one delta's reasoning: text for display, fields for replay.

        Upstreams put reasoning in non-standard fields, sometimes the same text
        in more than one; the first field with text is the one replayed.
        """

        text = ""
        for name in _REASONING_FIELDS:
            value = getattr(delta, name, None)
            if isinstance(value, str) and value:
                native_meta.setdefault("reasoning_field", name)
                text = value
                break

        raw_details = dump_model(getattr(delta, "reasoning_details", None))
        details = [item for item in raw_details if isinstance(item, dict)] if isinstance(raw_details, list) else []
        for detail in details:
            _append_reasoning_detail(native_meta.setdefault("reasoning_details", []), detail)
        if not text:
            text = "".join(str(item.get("text") or item.get("summary") or "") for item in details)

        if text:
            thinking_parts.append(text)
        return text


class DeepSeekAdapter(OpenAIChatAdapter):
    """DeepSeek's OpenAI-compatible chat endpoint.

    V4 supports both non-thinking and thinking modes. The shared "none" effort
    disables thinking; other explicit efforts enable thinking.
    """

    provider_id = "deepseek"
    label = "DeepSeek"
    default_base_url = "https://api.deepseek.com"
    env_api_key_names = ("DEEPSEEK_API_KEY",)
    default_models = ("deepseek-flash", "deepseek-v4-pro")
    auto_discoverable = True
    supports_reasoning_effort = True
    # DeepSeek's max_tokens caps reasoning and answer; max_completion_tokens
    # is silently ignored.
    max_tokens_field = "max_tokens"

    @override
    def _build_provider_payload_overrides(self, request: ProviderRequest) -> dict[str, Any]:
        effort = request.reasoning_effort
        if effort == "none":
            return {"extra_body": {"thinking": {"type": "disabled"}}}
        if effort:
            return {
                "reasoning_effort": effort,
                "extra_body": {"thinking": {"type": "enabled"}},
            }
        return {}

    @override
    def _serialize_reasoning(self, thinking_blocks: list[ThinkingBlock]) -> dict[str, Any]:
        # In thinking mode a request with tools must pass reasoning_content back
        # for every earlier assistant turn, or DeepSeek returns 400. Replies from
        # another model or from a turn with thinking disabled get "".
        return {"reasoning_content": _join_thinking(thinking_blocks)}


class ZAIAdapter(OpenAIChatAdapter):
    """Z.AI's OpenAI-compatible chat endpoint.

    GLM models think by default. The explicit thinking parameter is sent only
    so ``clear_thinking=False`` preserves reasoning across multi-turn tool loops.
    """

    provider_id = "zai"
    label = "Z.AI"
    default_base_url = "https://api.z.ai/api/paas/v4/"
    env_api_key_names = ("ZAI_API_KEY",)
    default_models = ("glm-5.4", "glm-5.3-flash")
    auto_discoverable = True
    supports_reasoning_effort = True
    # Z.AI only documents max_tokens; thinking tokens count inside its budget.
    max_tokens_field = "max_tokens"

    @override
    def _build_provider_payload_overrides(self, request: ProviderRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {"extra_body": {"thinking": {"type": "enabled", "clear_thinking": False}}}
        if request.reasoning_effort:
            payload["reasoning_effort"] = request.reasoning_effort
        return payload


class OpenRouterAdapter(OpenAIChatAdapter):
    """OpenRouter's OpenAI-compatible chat endpoint."""

    provider_id = "openrouter"
    label = "OpenRouter"
    default_base_url = "https://openrouter.ai/api/v1"
    env_api_key_names = ("OPENROUTER_API_KEY",)
    default_models = ("openrouter/auto",)
    auto_discoverable = True
    supports_reasoning_effort = True

    @override
    def _build_provider_payload_overrides(self, request: ProviderRequest) -> dict[str, Any]:
        extra_body: dict[str, Any] = {}
        if request.reasoning_effort:
            extra_body["reasoning"] = {"effort": request.reasoning_effort}
        # Routes every request of a session to the same upstream, keeping its cache warm.
        if request.session_id:
            extra_body["session_id"] = request.session_id
        # Claude caches only when asked; top-level cache_control moves the
        # breakpoint to the last cacheable block as the conversation grows.
        # "~anthropic/..." ids are OpenRouter's latest-in-family aliases.
        if request.model.removeprefix("~").startswith("anthropic/"):
            extra_body["cache_control"] = {"type": "ephemeral"}
        return {"extra_body": extra_body} if extra_body else {}


def _join_thinking(thinking_blocks: list[ThinkingBlock]) -> str:
    return "\n".join(block["text"] for block in thinking_blocks if block["text"])


def _tool_call_state(tool_calls: list[_ChatToolCallState], delta: Any) -> _ChatToolCallState:
    """Return the accumulated call that one streamed tool-call delta belongs to.

    Deltas are matched by index, then by id: some compatible upstreams omit
    the index, or send it only after the id. A delta with neither continues
    the latest call.
    """

    index = getattr(delta, "index", None)
    tool_id = getattr(delta, "id", None)
    state = next((state for state in tool_calls if index is not None and state.index == index), None) or next(
        (state for state in tool_calls if tool_id and state.tool_id == tool_id), None
    )
    if state is None:
        if index is None and not tool_id and tool_calls:
            return tool_calls[-1]
        state = _ChatToolCallState()
        tool_calls.append(state)
    if state.index is None:
        state.index = index
    return state


def _append_reasoning_detail(details: list[dict[str, Any]], detail: dict[str, Any]) -> None:
    """Merge one streamed ``reasoning_details`` entry into the accumulated list.

    OpenRouter streams an entry in pieces: consecutive text or summary pieces
    of one entry merge into it. A piece starts a new entry when its id or index
    differs, or when the text entry before it is already signed: a signature
    closes the block it signs. Encrypted entries never merge. A signature-only
    text piece has no text.
    """

    kind = detail.get("type")
    key = {"reasoning.text": "text", "reasoning.summary": "summary"}.get(kind)
    last = details[-1] if details else None
    if (
        key is not None
        and last is not None
        and last.get("type") == kind
        and not last.get("signature")
        and all(last.get(name) is None or detail.get(name) in (None, last[name]) for name in ("id", "index"))
    ):
        last[key] = (last.get(key) or "") + (detail.get(key) or "")
        # Later pieces fill what earlier ones lacked, e.g. the final signature.
        for name, value in detail.items():
            if value is not None and last.get(name) is None:
                last[name] = value
        return
    entry = dict(detail)
    if key is not None:
        entry[key] = entry.get(key) or ""
    details.append(entry)


def _media_content_part(block: ContentBlock) -> dict[str, Any] | None:
    """Return the content part for a text, image, or PDF block of a media user message."""

    match block["type"]:
        case "text" if block["text"]:
            return {"type": "text", "text": block["text"]}
        case "image":
            return {"type": "image_url", "image_url": {"url": f"data:{block['mime_type']};base64,{block['data']}"}}
        case "document":
            return {
                "type": "file",
                "file": {
                    "filename": block.get("name") or "document.pdf",
                    "file_data": f"data:{block['mime_type']};base64,{block['data']}",
                },
            }
    return None
