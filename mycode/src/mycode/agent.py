"""Multi-turn agent loop.

:class:`Agent` drives one conversation. Each call to :meth:`Agent.achat`
runs one user turn; when a ``session_dir`` is configured, every emitted
message is appended to the on-disk session log.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import random
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import groupby
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast
from uuid import uuid4

from mycode.attachments import AttachmentLike, build_attachment_blocks
from mycode.compact import (
    COMPACT_SUMMARY_PROMPT,
    DEFAULT_COMPACT_THRESHOLD,
    NothingToCompactError,
    build_marker,
    context_size,
    estimate_tokens,
    find_keep_from,
    project,
    should_compact,
    summary_text,
)
from mycode.events import (
    CancelledEvent,
    CompactEvent,
    ErrorEvent,
    Event,
    ReasoningDoneEvent,
    ReasoningEvent,
    RetryEvent,
    TextEvent,
    ToolDoneEvent,
    ToolOutputEvent,
    ToolStartEvent,
    UsageEvent,
    UserMessageEvent,
)
from mycode.hooks import Hooks, ToolHookContext
from mycode.messages import (
    CompactTrigger,
    ContentBlock,
    ConversationMessage,
    MessageMeta,
    StopReason,
    ToolUseBlock,
    build_message,
    merge_user_messages,
    text_block,
    thinking_block,
    tool_result_block,
    tool_use_block,
    user_text_message,
)
from mycode.models import infer_provider_from_model, resolve_model_metadata
from mycode.providers import get_provider_adapter
from mycode.providers.base import (
    DEFAULT_REQUEST_TIMEOUT,
    MessageDone,
    ProviderAdapter,
    ProviderError,
    ProviderRequest,
    ProviderStreamEvent,
    StreamStarted,
    StreamStartTimeoutError,
    TextDelta,
    ThinkingDelta,
    ToolCallStarted,
)
from mycode.session import SessionStore
from mycode.tools import (
    ToolContext,
    ToolExecutionResult,
    ToolSpec,
)
from mycode.usage import Cost, Usage, add_cost, add_usage, estimate_cost

logger = logging.getLogger(__name__)

# Sizing the output limit: the estimated part of the context (four characters
# per token) runs low on code, numbers and CJK text, so it counts this many
# times. The margin covers what neither part counts, such as chat template
# tokens.
_ESTIMATE_FACTOR = 2
_OUTPUT_MARGIN_TOKENS = 4_096
# Floor of the lowered output limit. With the estimate counted twice, the true
# room is usually larger than the computed room.
_MIN_OUTPUT_TOKENS = 4_096

PersistCallback = Callable[[ConversationMessage], Awaitable[None]]


@dataclass
class RunResult:
    """Collected result returned by :meth:`Agent.run`."""

    text: str = ""
    events: list[Event] = field(default_factory=list)
    error: str | None = None
    usage: UsageEvent | None = None
    cancelled: bool = False


class Agent:
    """Multi-turn tool-calling agent runtime."""

    def __init__(
        self,
        *,
        model: str,
        provider: str | None = None,
        session_dir: Path | None = None,
        session_id: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        messages: list[ConversationMessage] | None = None,
        max_turns: int | None = None,
        max_tokens: int | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        stream_start_timeout: float = 60.0,
        max_retries: int = 2,
        context_window: int | None = None,
        compact_threshold: float | None = None,
        reasoning_effort: str | None = None,
        legacy_max_tokens: bool = False,
        supports_image_input: bool | None = None,
        supports_pdf_input: bool | None = None,
        system: str = "",
        include_current_date: bool = False,
        tools: Sequence[ToolSpec] = (),
        hooks: Hooks | None = None,
        deps: object | None = None,
    ):
        self._active_run: _RunState | None = None
        self.set_model(
            model,
            provider=provider,
            api_key=api_key,
            api_base=api_base,
            reasoning_effort=reasoning_effort,
            legacy_max_tokens=legacy_max_tokens,
            max_tokens=max_tokens,
            context_window=context_window,
            supports_image_input=supports_image_input,
            supports_pdf_input=supports_pdf_input,
        )

        # Opaque application context handed to every tool and hook; the SDK
        # never reads it.
        self.deps = deps

        # Persistence is opt-in: a store is only created when ``session_dir``
        # is supplied. ``session_id`` is always populated (uuid when absent);
        # requests carry it even in memory-only mode.
        self.session_dir = session_dir
        self.session_id = (session_id or "").strip() or uuid4().hex
        self._store: SessionStore | None = SessionStore(data_dir=session_dir) if session_dir is not None else None
        self.transcript_path: str | None = str(self._store.messages_path(self.session_id)) if self._store else None

        self.max_turns = max_turns
        if request_timeout <= 0:
            raise ValueError("request_timeout must be positive")
        if stream_start_timeout <= 0:
            raise ValueError("stream_start_timeout must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self.request_timeout = float(request_timeout)
        self.stream_start_timeout = float(stream_start_timeout)
        self.max_retries = int(max_retries)
        self.compact_threshold = compact_threshold if compact_threshold is not None else DEFAULT_COMPACT_THRESHOLD

        self.system = system
        self.include_current_date = include_current_date
        self.hooks = hooks or Hooks()

        # History resolution:
        # - messages is None → auto-resume from disk if the session exists
        # - messages is [] or [...] → use as-is; refuse if it would overwrite disk
        if messages is None:
            messages = self._store.load_messages_sync(self.session_id) if self._store is not None else []
        elif self._store is not None and self._store.session_exists(self.session_id):
            msg = (
                f"session {self.session_id!r} already exists on disk; "
                "pass messages=None to resume or choose a different session_id"
            )
            raise ValueError(msg)
        self.messages: list[ConversationMessage] = list(messages)

        # The tools declared to the model, by name, in definition order.
        self.tools: Mapping[str, ToolSpec] = MappingProxyType({spec.name: spec for spec in tools})
        if len(self.tools) != len(tools):
            raise ValueError(f"duplicate tool name in specs: {[spec.name for spec in tools]}")

    def set_model(
        self,
        model: str,
        *,
        provider: str | None = None,
        api_key: str | None = None,
        api_base: str | None = None,
        reasoning_effort: str | None = None,
        legacy_max_tokens: bool = False,
        max_tokens: int | None = None,
        context_window: int | None = None,
        supports_image_input: bool | None = None,
        supports_pdf_input: bool | None = None,
    ) -> None:
        """Switch to ``model``, keeping the history and the execution config.

        Every model and endpoint setting is replaced: an omitted argument takes
        its constructor default, not the previous value, so a custom endpoint
        needs ``api_key`` / ``api_base`` again. Capability fields and pricing
        are re-resolved against the metadata catalog; explicit arguments win,
        then the catalog, then a conservative default. On error the current
        settings are kept.
        """

        if self._active_run is not None:
            raise RuntimeError("cannot switch model during an active operation")
        if provider is None:
            provider = infer_provider_from_model(model)
            if provider is None:
                raise ValueError(f"could not infer provider for model {model!r}; pass provider= explicitly")
        meta = resolve_model_metadata(
            provider=provider,
            model=model,
            max_output_tokens=max_tokens,
            context_window=context_window,
            supports_image_input=supports_image_input,
            supports_pdf_input=supports_pdf_input,
        )

        self.model = model
        self.provider = provider
        self.api_key = api_key
        self.api_base = api_base
        self.reasoning_effort = reasoning_effort
        # Whether the endpoint only implements the legacy max_tokens field.
        self.legacy_max_tokens = legacy_max_tokens
        self.max_tokens: int = meta.max_output_tokens or 16_384
        self.context_window: int = meta.context_window or 128_000
        self.model_pricing: dict[str, Any] | None = meta.pricing
        self.supports_image_input: bool = bool(meta.supports_image_input)
        self.supports_pdf_input: bool = bool(meta.supports_pdf_input)

    def cancel(self) -> None:
        """Request a user stop; the active operation finishes its own cleanup."""

        run = self._active_run
        if run is None:
            return
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is run.loop:
            run.cancel()
            return
        try:
            run.loop.call_soon_threadsafe(run.cancel)
        except RuntimeError:
            # The captured run may have finished and closed its loop meanwhile.
            if self._active_run is run:
                raise

    def steer(self, message: str | ConversationMessage) -> bool:
        """Queue a user message for the next step boundary of the running chat.

        Call from the run's event loop. Returns ``False`` when no chat is
        accepting steers: none is active, it is finishing, it is a compact
        operation, or a stop was requested. Raises ``ValueError`` for another
        role or for image/PDF input the model does not support.
        """

        steer_message = self._user_message(message)
        run = self._active_run
        if run is None or not run.accepting_steers or run.cancel_requested:
            return False
        run.steers.append(steer_message)
        return True

    def take_steers(self) -> list[ConversationMessage]:
        """Remove and return the steers not yet delivered."""

        run = self._active_run
        if run is None:
            return []
        steers, run.steers = run.steers, []
        return steers

    def pending_steers(self) -> list[ConversationMessage]:
        """Return the steers not yet delivered, leaving them pending."""

        return list(self._active_run.steers) if self._active_run is not None else []

    def clear(self) -> None:
        """Drop the in-memory conversation history."""

        if self._active_run is not None:
            raise RuntimeError("cannot clear history during an active operation")
        self.messages = []

    async def achat(
        self,
        user_input: str | ConversationMessage,
        *,
        attachments: Sequence[AttachmentLike] = (),
        on_persist: PersistCallback | None = None,
    ) -> AsyncGenerator[Event, None]:
        """Run the full agent loop for one user message."""

        terminal: Event | None = None
        async with self._run_scope() as run:
            run.accepting_steers = True
            try:
                async with aclosing(self._achat(run, user_input, attachments, on_persist)) as stream:
                    async for event in stream:
                        yield event
                run.check_cancelled()
            except _RunCancelled:
                terminal = CancelledEvent()
            except _TurnFailed as exc:
                terminal = ErrorEvent(message=str(exc))
        if terminal is not None:
            yield terminal

    def run(
        self,
        user_input: str | ConversationMessage,
        *,
        attachments: Sequence[AttachmentLike] = (),
        on_persist: PersistCallback | None = None,
    ) -> RunResult:
        """Run one user turn synchronously and collect the streamed result."""

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Agent.run() cannot run inside an active event loop; use Agent.achat() instead")

        async def collect() -> RunResult:
            result = RunResult()
            text_parts: list[str] = []
            async for event in self.achat(user_input, attachments=attachments, on_persist=on_persist):
                if not isinstance(event, ToolOutputEvent):
                    result.events.append(event)
                match event:
                    case TextEvent(delta=delta):
                        text_parts.append(delta)
                    case UsageEvent():
                        result.usage = event
                    case ErrorEvent(message=message) if result.error is None:
                        result.error = message
                    case CancelledEvent():
                        result.cancelled = True
            result.text = "".join(text_parts)
            return result

        return asyncio.run(collect())

    async def acompact(
        self,
        *,
        on_persist: PersistCallback | None = None,
    ) -> ConversationMessage:
        """Compact now; raise NothingToCompactError for empty context or CancelledError on stop."""

        try:
            async with self._run_scope() as run:
                adapter = get_provider_adapter(self.provider)
                marker = await self._summarize(run, adapter, trigger="manual")
                await self._commit(marker, on_persist)
                run.check_cancelled()
                return marker
        except _RunCancelled:
            raise asyncio.CancelledError from None

    def compact(
        self,
        *,
        on_persist: PersistCallback | None = None,
    ) -> ConversationMessage:
        """Compact the conversation synchronously; see :meth:`acompact`."""

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Agent.compact() cannot run inside an active event loop; use Agent.acompact() instead")

        return asyncio.run(self.acompact(on_persist=on_persist))

    @asynccontextmanager
    async def _run_scope(self) -> AsyncGenerator[_RunState, None]:
        if self._active_run is not None:
            raise RuntimeError("Agent already has an active operation")
        run = _RunState(asyncio.get_running_loop())
        self._active_run = run
        try:
            yield run
        finally:
            self._active_run = None

    # ------------------------------------------------------------------
    # Agent loop
    # ------------------------------------------------------------------

    async def _achat(
        self,
        run: _RunState,
        user_input: str | ConversationMessage,
        attachments: Sequence[AttachmentLike],
        on_persist: PersistCallback | None,
    ) -> AsyncGenerator[Event, None]:
        """Run one user turn; raising ``_TurnFailed`` ends it with an ``error`` event."""

        attachment_blocks: list[ContentBlock] = []
        if attachments:
            async with run.task(asyncio.to_thread(build_attachment_blocks, attachments)) as task:
                attachment_blocks = await asyncio.shield(task)
        try:
            user_message = self._user_message(user_input, attachment_blocks)
        except ValueError as exc:
            raise _TurnFailed(str(exc)) from None
        run.check_cancelled()
        await self._commit(user_message, on_persist)

        adapter = get_provider_adapter(self.provider)
        segment = _TurnSegment(user_message)
        context_tokens: int | None = None
        auto_compact = True
        steps = 0
        while True:
            if auto_compact and should_compact(self.messages, self.context_window, self.compact_threshold):
                marker = await self._auto_compact(run, adapter, on_persist)
                if marker is None:
                    # Repeating a failed summary request on every step would only add cost.
                    auto_compact = False
                else:
                    yield CompactEvent(trigger="auto")
                    # Summary usage is billed, but does not describe the normal context size.
                    segment.add(marker)
                    yield segment.usage_event(context_tokens, marker)

            run.check_cancelled()
            # Steers are delivered at step boundaries, so the first request
            # carries the user's message alone.
            if steps and run.steers:
                steers, run.steers = run.steers, []
                # The merged message closes the current segment and opens the
                # next, so usage, cost and the duration anchor restart from it.
                steer_message = merge_user_messages(steers, steer=True)
                await self._commit(steer_message, on_persist)
                yield segment.usage_event(context_tokens, steer_message)
                yield UserMessageEvent(message=steer_message)
                segment = _TurnSegment(steer_message)

            run.check_cancelled()
            # Checked after delivery, so steers pending at the limit are
            # committed before the turn fails.
            if self.max_turns is not None and steps >= self.max_turns:
                raise _TurnFailed("max_turns reached")
            steps += 1

            response = _StreamedResponse()
            async with aclosing(self._stream_response(run, adapter, response, on_persist)) as events:
                async for event in events:
                    yield event
            assistant_message = response.message
            if assistant_message is None:
                raise _TurnFailed("provider produced no assistant message")

            response.stamp_thinking(assistant_message["content"])
            self._finalize_request_message(assistant_message)
            meta = assistant_message["meta"]
            stop_reason = meta.get("stop_reason")
            if stop_reason == "error":
                meta.setdefault("error", "provider returned an error response")
            await self._commit(assistant_message, on_persist)

            context_tokens = (meta.get("usage") or {}).get("total_tokens")
            segment.add(assistant_message)
            yield segment.usage_event(context_tokens, assistant_message)
            if stop_reason == "error":
                raise _TurnFailed(meta["error"])

            tool_calls = [block for block in assistant_message["content"] if block["type"] == "tool_use"]
            if tool_calls:
                async with aclosing(self._run_tool_calls(run, tool_calls, stop_reason, on_persist)) as events:
                    async for event in events:
                        yield event

            run.check_cancelled()
            # The check for pending steers and closing the run to new ones share
            # one synchronous stretch, so no steer is accepted after the final
            # check and dropped.
            if not tool_calls and not run.steers:
                run.accepting_steers = False
                return

    async def _stream_response(
        self,
        run: _RunState,
        adapter: ProviderAdapter,
        response: _StreamedResponse,
        on_persist: PersistCallback | None,
    ) -> AsyncGenerator[Event, None]:
        """Stream one provider response into ``response``.

        If the stream breaks off after visible output, that output is committed
        as a partial assistant message so the log matches what was shown; its
        ``stop_reason`` keeps it out of provider replay.
        """

        request = self._build_request(self.messages)
        stream = self._stream_provider_turn(run, adapter, request)
        try:
            async for provider_event in stream:
                run.check_cancelled()
                if (
                    isinstance(provider_event, TextDelta | ToolCallStarted | MessageDone)
                    and (done := response.end_thinking()) is not None
                ):
                    yield done
                match provider_event:
                    case RetryEvent():
                        # The next attempt thinks from the start, so it is timed anew.
                        response.thinking_started_at = None
                        response.thinking_ms.clear()
                        yield provider_event
                    case ThinkingDelta(text=text):
                        response.add("thinking", text)
                        yield ReasoningEvent(delta=text)
                    case TextDelta(text=text):
                        response.add("text", text)
                        yield TextEvent(delta=text)
                    case MessageDone(message=message):
                        response.message = message
        except (_RunCancelled, asyncio.CancelledError, GeneratorExit, Exception) as exc:
            failed = isinstance(exc, Exception)
            if failed:
                logger.exception("Provider request failed")
            if response.parts:
                done = response.end_thinking()
                partial = self._partial_assistant_message(response, error=str(exc) if failed else None)
                await self._commit(partial, on_persist)
                # After an error or a user stop the caller still receives events.
                if done is not None and isinstance(exc, Exception | _RunCancelled):
                    yield done
            if failed:
                raise _TurnFailed(str(exc)) from exc
            raise
        finally:
            # Closing errors must propagate; the generator may already be
            # unwinding and cannot yield another event.
            await stream.aclose()

    async def _auto_compact(
        self,
        run: _RunState,
        adapter: ProviderAdapter,
        on_persist: PersistCallback | None,
    ) -> ConversationMessage | None:
        """Compact past history; on failure log it and return ``None``."""

        try:
            marker = await self._summarize(run, adapter, trigger="auto")
        except Exception:
            if run.cancel_requested:
                raise
            # A failed summary must not end the turn; the next request sends
            # the full history instead.
            logger.warning("Context compaction failed, continuing without compaction", exc_info=True)
            return None
        await self._commit(marker, on_persist)
        return marker

    async def _summarize(
        self,
        run: _RunState,
        adapter: ProviderAdapter,
        *,
        trigger: CompactTrigger,
    ) -> ConversationMessage:
        """Build a compact marker; callers own persistence and its failures.

        The summary request is the normal request cut at the tail, plus the
        summary prompt, so providers can reuse the cached prefix.
        """

        keep_from = find_keep_from(self.messages, self.context_window)
        if keep_from is None:
            raise NothingToCompactError("nothing to compact")

        request = self._build_request(self.messages[:keep_from], user_text_message(COMPACT_SUMMARY_PROMPT))
        response: ConversationMessage | None = None
        async with aclosing(self._stream_provider_turn(run, adapter, request)) as stream:
            async for provider_event in stream:
                if isinstance(provider_event, MessageDone):
                    response = provider_event.message
        if response is None:
            raise ValueError("compaction produced no response")
        summary = summary_text(response)

        run.check_cancelled()

        self._finalize_request_message(response)
        return build_marker(
            summary,
            trigger=trigger,
            provider=self.provider,
            model=self.model,
            context_window=self.context_window,
            usage=response["meta"].get("usage"),
            cost=response["meta"].get("cost"),
            keep_from=keep_from,
        )

    def _finalize_request_message(self, message: ConversationMessage) -> None:
        """Attach the context window and, unless the provider reported one, the estimated cost."""

        meta = message.setdefault("meta", {})
        meta["context_window"] = self.context_window
        if "cost" not in meta and (cost := estimate_cost(meta.get("usage") or {}, self.model_pricing)) is not None:
            meta["cost"] = cost

    def _partial_assistant_message(self, response: _StreamedResponse, *, error: str | None) -> ConversationMessage:
        """Build the assistant message committed for a stream that broke off."""

        meta: MessageMeta = {
            "provider": self.provider,
            "model": self.model,
            "context_window": self.context_window,
            "stop_reason": "cancelled" if error is None else "error",
        }
        if error is not None:
            meta["error"] = error
        return build_message("assistant", response.partial_content(), meta=meta)

    async def _commit(
        self,
        message: ConversationMessage,
        on_persist: PersistCallback | None,
    ) -> None:
        """Commit one message to the timeline: stamp, persist, publish.

        ``meta.created_at`` is stamped here unless the caller supplied one.
        ``on_persist`` runs before the session store. The message joins
        ``self.messages`` only once its commit succeeded, so memory never runs
        ahead of the log.
        """

        meta = message.setdefault("meta", {})
        meta.setdefault("created_at", datetime.now(UTC).isoformat())

        if on_persist is None and self._store is None:
            self.messages.append(message)
            return

        async def persist() -> None:
            if on_persist is not None:
                await on_persist(message)
            if self._store is not None:
                await self._store.append_message(self.session_id, message)

        # The task lets the commit survive cancellation: once persistence has
        # started, it runs to completion before cancellation is reported.
        task = asyncio.create_task(persist())
        try:
            await _finish_task(task)
        finally:
            # exception() raises on a cancelled task, so that is checked first.
            if not task.cancelled() and task.exception() is None:
                self.messages.append(message)

    def _user_message(
        self,
        user_input: str | ConversationMessage,
        attachment_blocks: Sequence[ContentBlock] = (),
    ) -> ConversationMessage:
        """Build a new user message from the input plus attachment blocks.

        Raises ``ValueError`` for another role or for image/PDF input the model
        does not support.
        """

        if isinstance(user_input, str):
            message = user_text_message(user_input)
        elif user_input.get("role", "user") != "user":
            raise ValueError("user input must be a user message")
        else:
            content = [block.copy() for block in user_input["content"]]
            message = build_message("user", content, meta=user_input.get("meta"))
        message["content"].extend(attachment_blocks)

        for block_type, supported, label in (
            ("image", self.supports_image_input, "image input"),
            ("document", self.supports_pdf_input, "PDF input"),
        ):
            if not supported and any(block["type"] == block_type for block in message["content"]):
                raise ValueError(f"current model does not support {label}")
        return message

    # ------------------------------------------------------------------
    # Tool execution
    # ------------------------------------------------------------------

    async def _run_tool_calls(
        self,
        run: _RunState,
        tool_calls: list[ToolUseBlock],
        stop_reason: StopReason | None,
        on_persist: PersistCallback | None,
    ) -> AsyncGenerator[Event, None]:
        """Run one response's tool calls and commit their results in call order."""

        results: dict[str, ToolExecutionResult] = {}
        for group in self._tool_groups(tool_calls):
            run.check_cancelled()
            async with aclosing(self._run_tool_group(run, group, stop_reason, results)) as events:
                async for event in events:
                    yield event
            if run.cancel_requested:
                # Skip remaining groups; the results collected so far are
                # still persisted below.
                break

        # Results keep the call order whatever order the calls finished in.
        blocks: list[ContentBlock] = []
        for tool_call in tool_calls:
            result = results.get(tool_call["id"])
            if result is not None:
                blocks.append(
                    tool_result_block(
                        tool_use_id=tool_call["id"],
                        output=result.output,
                        metadata=result.metadata,
                        is_error=result.is_error,
                        content=result.content,
                    )
                )
        await self._commit(build_message("user", blocks), on_persist)

    def _tool_groups(self, tool_calls: list[ToolUseBlock]) -> list[list[ToolUseBlock]]:
        """Split tool calls into runs of consecutive parallel-safe calls; any other call stands alone."""

        groups: list[list[ToolUseBlock]] = []
        previous_safe = False
        for tool_call in tool_calls:
            spec = self.tools.get(tool_call["name"])
            safe = spec is not None and spec.parallel_safe
            if safe and previous_safe:
                groups[-1].append(tool_call)
            else:
                groups.append([tool_call])
            previous_safe = safe
        return groups

    async def _run_tool_group(
        self,
        run: _RunState,
        tool_calls: list[ToolUseBlock],
        stop_reason: StopReason | None,
        results: dict[str, ToolExecutionResult],
    ) -> AsyncGenerator[Event, None]:
        """Run tool calls concurrently and yield their events as they arrive.

        Each call has at most one event waiting for the consumer, so a slow
        consumer still bounds live output in the call's own buffer.
        """

        queue: asyncio.Queue[tuple[Event, asyncio.Future[None]] | BaseException | None] = asyncio.Queue()
        consumer_left = False

        async def deliver(event: Event) -> None:
            """Hand ``event`` to the consumer and wait until it took it."""

            if consumer_left:
                return
            delivered: asyncio.Future[None] = run.loop.create_future()
            queue.put_nowait((event, delivered))
            await delivered

        async def pump(tool_call: ToolUseBlock) -> None:
            try:
                error = _tool_call_error(tool_call, stop_reason)
                spec = self.tools.get(tool_call["name"])
                results[tool_call["id"]] = await self._run_tool_call(run, tool_call, spec, deliver, error=error)
            except BaseException as exc:
                queue.put_nowait(exc)
                raise
            queue.put_nowait(None)

        pumps = [asyncio.create_task(pump(tool_call)) for tool_call in tool_calls]
        surfaced: BaseException | None = None
        try:
            for _ in pumps:
                while (item := await queue.get()) is not None:
                    if isinstance(item, BaseException):
                        # Tool failures arrive as tool_done results; this one
                        # broke the run itself, so the siblings stop with it.
                        surfaced = item
                        raise item
                    event, delivered = item
                    try:
                        yield event
                    finally:
                        # Cancelling a waiting pump cancels its future too.
                        if not delivered.done():
                            delivered.set_result(None)
        finally:
            # Nothing reads the queue from here on: release the calls waiting
            # for the consumer, nested ones included, so they can wind down.
            consumer_left = True
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, tuple) and not item[1].done():
                    item[1].set_result(None)
            for task in pumps:
                task.cancel()
            outcomes = await _finish_task(asyncio.gather(*pumps, return_exceptions=True))
            # A failure in a sibling's cleanup still propagates, as it would
            # from a serial call; the cancellations sent above do not.
            for outcome in outcomes:
                if (
                    isinstance(outcome, BaseException)
                    and outcome is not surfaced
                    and not isinstance(outcome, asyncio.CancelledError)
                ):
                    raise outcome

    async def _run_tool_call(
        self,
        run: _RunState,
        tool_use: ToolUseBlock,
        spec: ToolSpec | None,
        deliver: Callable[[Event], Awaitable[None]],
        *,
        error: str | None = None,
        parent: ToolHookContext[Any] | None = None,
        gate: _NestedGate | None = None,
    ) -> ToolExecutionResult:
        """Run one tool call, deliver its events, and return its result.

        ``spec`` is the tool to run, ``None`` when the model named one it was
        not given. ``error`` rejects the call before it runs. With ``parent`` the call is
        a nested one made through ``ToolContext.acall``: its events name the
        parent, ``gate`` orders it among its siblings, and cancelling it gives
        up this call alone instead of stopping the run. A call given up ends
        cancelled, unless its tool had returned: then that result stands.
        """

        tool_id = tool_use["id"]
        parent_id = parent.tool_call_id if parent is not None else None

        def done(result: ToolExecutionResult) -> ToolDoneEvent:
            return ToolDoneEvent(
                tool_use_id=tool_id,
                output=result.output,
                is_error=result.is_error,
                metadata=result.metadata or None,
                content=result.content or None,
                parent_tool_use_id=parent_id,
            )

        try:
            # Surface the tool to the UI before running hooks so the call is
            # always visible — even when a hook is awaiting a permission decision.
            await deliver(ToolStartEvent(tool_call=tool_use.copy(), parent_tool_use_id=parent_id))
            result = await self._tool_call_result(run, tool_use, spec, deliver, error, parent, gate)
        except (_RunCancelled, asyncio.CancelledError) as exc:
            result = ToolExecutionResult(output="error: cancelled", is_error=True)
            if parent is not None:
                # Its task ends cancelled whether the run stopped or the calling
                # tool gave the call up: a stop often does both, in either order.
                # The call's row still gets an end.
                await deliver(done(result))
                raise asyncio.CancelledError from None
            if isinstance(exc, asyncio.CancelledError):
                raise
        try:
            await deliver(done(result))
        except asyncio.CancelledError:
            if parent is None:
                raise
            # Given up with its end already on the way to the consumer: the result stands.
        return result

    async def _tool_call_result(
        self,
        run: _RunState,
        tool_use: ToolUseBlock,
        spec: ToolSpec | None,
        deliver: Callable[[Event], Awaitable[None]],
        error: str | None,
        parent: ToolHookContext[Any] | None,
        gate: _NestedGate | None,
    ) -> ToolExecutionResult:
        tool_id, name, args = tool_use["id"], tool_use["name"], tool_use["input"]
        if error is None:
            run.check_cancelled()
            if spec is None:
                error = f"error: unknown tool: {name}"
        if error is not None or spec is None:
            return ToolExecutionResult(output=error or "", is_error=True)

        hook_ctx = ToolHookContext(
            session_id=self.session_id,
            deps=self.deps,
            provider=self.provider,
            model=self.model,
            tool_call_id=tool_id,
            tool_name=name,
            tool_input=args,
            tool=spec,
            parent=parent,
        )
        output_buffer = _ToolOutputBuffer(run.loop) if spec.streams_output else None
        nested = _NestedCalls()
        ctx = ToolContext(
            deps=self.deps,
            supports_image_input=self.supports_image_input,
            tool_call_id=tool_id,
            emit=output_buffer.append if output_buffer else None,
            nested=functools.partial(self._start_nested_call, run, hook_ctx, nested, deliver),
        )
        task: asyncio.Future[ToolExecutionResult] | None = None
        stands = False
        try:
            execution = self._execute_tool(run, hook_ctx, ctx, args, gate, nested)
            async with run.task(execution, stops_run=parent is None) as task:
                try:
                    if output_buffer is not None:
                        # The done callback wakes the consumer even when the tool
                        # task is cancelled before its coroutine starts.
                        task.add_done_callback(lambda _task: output_buffer.finish())
                        while (pending := await output_buffer.get()) is not None:
                            output, metadata = pending
                            if (output or metadata is not None) and not run.cancel_requested:
                                await deliver(
                                    ToolOutputEvent(
                                        tool_use_id=tool_id,
                                        output=output,
                                        metadata=metadata,
                                        parent_tool_use_id=hook_ctx.parent.tool_call_id if hook_ctx.parent else None,
                                    )
                                )
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    # What the tool returns stands if this cancellation does not interrupt it.
                    stands = task.done() or run.is_refusing(task)
                    raise
        except asyncio.CancelledError:
            # A nested call given up by its caller.
            if parent is None or not stands or task is None or task.cancelled() or task.exception() is not None:
                raise
            return task.result()

    def _start_nested_call(
        self,
        run: _RunState,
        parent: ToolHookContext[Any],
        nested: _NestedCalls,
        deliver: Callable[[Event], Awaitable[None]],
        spec: ToolSpec,
        args: dict[str, Any],
    ) -> asyncio.Task[ToolExecutionResult]:
        """``ToolContext.nested`` of the call ``parent``: start a nested call to ``spec``, numbered under its id.

        The call runs in a task of its own, so it ends with ``parent`` even
        when the tool stops waiting for it.
        """

        if nested.closed:
            raise RuntimeError(f"{parent.tool_name} has ended and cannot call {spec.name}")
        nested.count += 1
        tool_use = tool_use_block(tool_id=f"{parent.tool_call_id}/{nested.count}", name=spec.name, input=args)
        task = asyncio.create_task(self._run_tool_call(run, tool_use, spec, deliver, parent=parent, gate=nested.gate))
        nested.tasks.add(task)
        task.add_done_callback(nested.tasks.discard)
        return task

    async def _execute_tool(
        self,
        run: _RunState,
        hook_ctx: ToolHookContext[Any],
        ctx: ToolContext[Any],
        args: dict[str, Any],
        gate: _NestedGate | None,
        nested: _NestedCalls,
    ) -> ToolExecutionResult:
        """One execution policy for hooks and both streaming and non-streaming tools."""

        try:
            async with run.before_tool_lock:
                result = await self.hooks._run_before_tool(hook_ctx, run.check_cancelled)
        except Exception as exc:
            return ToolExecutionResult(output=f"error: tool hook failed: {exc}", is_error=True)
        # run.cancel() keeps this task owned when the stop is requested from
        # inside it, so ownership means a hook stopped its own call and its
        # refusal result survives. An outside stop cancels this task and
        # discards whatever the hooks returned.
        if run.cancel_requested and result is not None and result.is_error and asyncio.current_task() in run.tasks:
            return result
        run.check_cancelled()

        if result is None:
            try:
                async with gate.hold(shared=hook_ctx.tool.parallel_safe) if gate is not None else nullcontext():
                    try:
                        result = await hook_ctx.tool.execute(ctx, args)
                    finally:
                        await nested.end()
            except Exception as exc:
                result = ToolExecutionResult(output=f"error: {exc}", is_error=True)
        if run.cancel_requested:
            return replace(result, is_error=True)

        try:
            result = await self.hooks._run_after_tool(hook_ctx, result, run.check_cancelled)
        except Exception:
            logger.exception(
                "after_tool hook failed for %s (call %s)",
                hook_ctx.tool_name,
                hook_ctx.tool_call_id,
            )
        run.check_cancelled()
        return result

    # ------------------------------------------------------------------
    # Provider streaming
    # ------------------------------------------------------------------

    async def _stream_provider_turn(
        self,
        run: _RunState,
        adapter: ProviderAdapter,
        request: ProviderRequest,
    ) -> AsyncGenerator[ThinkingDelta | TextDelta | ToolCallStarted | MessageDone | RetryEvent, None]:
        """Stream one provider turn, retrying failed attempts before visible output.

        Yields a ``retry`` event before each new attempt. Once thinking or
        reply text has been yielded, failures propagate instead of retrying.
        Adapter ``StreamStarted`` markers are consumed here and never reach
        the caller.
        """

        max_attempts = self.max_retries + 1
        for attempt in range(1, max_attempts + 1):
            visible_output_emitted = False
            try:
                async with aclosing(self._stream_provider_attempt(run, adapter, request)) as stream:
                    async for event in stream:
                        if isinstance(event, StreamStarted):
                            continue
                        if isinstance(event, ThinkingDelta | TextDelta) and event.text:
                            visible_output_emitted = True
                        yield event
                return
            except ProviderError as exc:
                if run.cancel_requested or visible_output_emitted or not exc.retryable or attempt >= max_attempts:
                    raise
                delay = self._retry_delay(attempt, exc)
                yield RetryEvent(
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    delay_seconds=round(delay, 3),
                    reason=exc.reason,
                    message=str(exc),
                    status_code=exc.status_code,
                )
                async with run.task(asyncio.sleep(delay)) as wait:
                    await asyncio.shield(wait)
                run.check_cancelled()

    async def _stream_provider_attempt(
        self,
        run: _RunState,
        adapter: ProviderAdapter,
        request: ProviderRequest,
    ) -> AsyncGenerator[ProviderStreamEvent, None]:
        """Iterate one provider attempt with cancellation and the start deadline.

        The deadline covers everything up to the first upstream event: DNS,
        connect, request upload, response headers, and the wait for the first
        SSE event or chunk.
        """

        provider_stream: AsyncIterator[ProviderStreamEvent] = adapter.stream_turn(request)
        started = False

        try:
            while True:
                run.check_cancelled()
                try:
                    async with run.task(anext(provider_stream)) as task:
                        if started:
                            event = await asyncio.shield(task)
                        else:
                            try:
                                event = await asyncio.wait_for(asyncio.shield(task), self.stream_start_timeout)
                            except TimeoutError:
                                raise StreamStartTimeoutError(
                                    f"no provider stream event received within {self.stream_start_timeout:g}s"
                                ) from None
                except StopAsyncIteration:
                    return

                run.check_cancelled()
                started = True
                yield event
        finally:
            # Runs before the retry loop backs off, so a failed attempt's
            # stream is closed before the next attempt starts.
            close = cast(Callable[[], Awaitable[None]] | None, getattr(provider_stream, "aclose", None))
            if close is not None:
                await _finish_task(asyncio.ensure_future(close()))

    def _retry_delay(self, failed_attempts: int, error: ProviderError) -> float:
        """Backoff before the next attempt: Retry-After when sane, else exponential."""

        if error.retry_after is not None and 0 < error.retry_after <= 60:
            return error.retry_after
        base = min(8.0, 0.5 * 2 ** (failed_attempts - 1))
        return base * (1 - 0.25 * random.random())

    def _build_request(self, history: list[ConversationMessage], *extra: ConversationMessage) -> ProviderRequest:
        """Build the request that sends the projection of ``history``, then ``extra``, with the agent's current settings.

        With ``include_current_date`` the projection also carries the date
        notices.

        The output limit is the model's maximum, lowered to the room the
        context leaves in the window, but not below ``_MIN_OUTPUT_TOKENS``.
        The room counts the reported part of the context once and the
        estimated part ``_ESTIMATE_FACTOR`` times.
        """

        messages = project(history, self.transcript_path)
        if self.include_current_date:
            messages = _with_date_notices(messages)
        tools = [spec.definition for spec in self.tools.values()]
        if (size := context_size(history)) is not None:
            reported, estimated = size
        else:
            # No response has reported usage for this context: estimate the whole request.
            reported = 0
            estimated = sum(map(estimate_tokens, messages)) + (len(self.system) + len(json.dumps(tools))) // 4
        estimated += sum(map(estimate_tokens, extra))
        room = self.context_window - reported - _ESTIMATE_FACTOR * estimated - _OUTPUT_MARGIN_TOKENS
        return ProviderRequest(
            provider=self.provider,
            model=self.model,
            session_id=self.session_id,
            messages=[*messages, *extra],
            system=self.system,
            tools=tools,
            max_tokens=min(self.max_tokens, max(room, _MIN_OUTPUT_TOKENS)),
            api_key=self.api_key,
            api_base=self.api_base,
            reasoning_effort=self.reasoning_effort,
            legacy_max_tokens=self.legacy_max_tokens,
            supports_image_input=self.supports_image_input,
            supports_pdf_input=self.supports_pdf_input,
            request_timeout=self.request_timeout,
        )


# ------------------------------------------------------------------
# Run control
# ------------------------------------------------------------------


class _RunCancelled(BaseException):
    """A user stop request, distinct from cancellation of the caller's task."""


class _TurnFailed(Exception):
    """Ends the running chat turn with an ``error`` event carrying this message."""


async def _finish_task[T](task: asyncio.Future[T]) -> T:
    """Finish owned cleanup or persistence before propagating caller cancellation."""

    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            interrupted = True
    result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


@dataclass
class _RunState:
    loop: asyncio.AbstractEventLoop
    cancel_requested: bool = False
    # Interruptible tasks; parallel tool calls own one each.
    tasks: set[asyncio.Future[Any]] = field(default_factory=set)
    # before_tool hooks never overlap, so reviews of parallel calls come one at a time.
    before_tool_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Only a chat run accepts steers, and only until it decides to finish.
    accepting_steers: bool = False
    steers: list[ConversationMessage] = field(default_factory=list)

    def cancel_task(self, task: asyncio.Future[Any]) -> None:
        if task not in self.tasks:
            return
        # Releasing the task first protects its cleanup even if the tool calls uncancel().
        self.tasks.remove(task)
        if task.done():
            return
        if not isinstance(task, asyncio.Task) or not task.cancelling():
            task.cancel()

    def cancel(self) -> None:
        if not self.cancel_requested:
            self.cancel_requested = True
            # A hook requesting the stop itself must be able to finish its refusal.
            current = asyncio.current_task()
            for task in [task for task in self.tasks if task is not current]:
                self.cancel_task(task)

    def check_cancelled(self) -> None:
        if self.cancel_requested:
            raise _RunCancelled

    def is_refusing(self, task: asyncio.Future[Any]) -> bool:
        """Whether ``task`` is the one a stop does not interrupt: a hook finishing the refusal it stopped the run with."""

        return self.cancel_requested and task in self.tasks

    @asynccontextmanager
    async def task[T](
        self, awaitable: Awaitable[T], *, stops_run: bool = True
    ) -> AsyncGenerator[asyncio.Future[T], None]:
        """Own one interruptible task, including its cancellation cleanup.

        Cancelling the task that runs this scope stops the whole run, unless
        ``stops_run`` is false: then it ends only the owned task, and not even
        that one while it finishes a refusal.
        """

        caller = asyncio.current_task()
        assert caller is not None
        cancelling = caller.cancelling()
        task = asyncio.ensure_future(awaitable)
        self.tasks.add(task)
        if self.cancel_requested:
            self.cancel_task(task)
        try:
            yield task
        except asyncio.CancelledError:
            # Either the task running this scope was cancelled from outside
            # (for example by asyncio.timeout), or run.cancel() stopped the
            # owned task. An outside cancellation propagates, and the stop is
            # recorded first so nested scopes and cleanup still wind down; a
            # stop of the owned task is reported as _RunCancelled instead.
            # The cancel count separates the two cases: a count above the one
            # recorded on entry came from outside. A task that did not enter
            # the scope has no recorded count, so any pending cancellation in
            # it counts as outside.
            current = asyncio.current_task()
            assert current is not None
            baseline = cancelling if current is caller else 0
            if current.cancelling() > baseline or not self.cancel_requested:
                if stops_run:
                    # Every owned task stops now, so a tool waiting for its nested calls is not left waiting.
                    self.cancel()
                raise
            raise _RunCancelled from None
        except GeneratorExit:
            self.cancel_requested = True
            raise
        finally:
            try:
                if not task.done():
                    # Giving up the call of a hook that is finishing a refusal does not interrupt it.
                    if stops_run or not self.is_refusing(task):
                        self.cancel_task(task)
                    (outcome,) = await _finish_task(asyncio.gather(task, return_exceptions=True))
                else:
                    outcome = None if task.cancelled() else task.exception()
                if isinstance(outcome, BaseException) and not isinstance(
                    outcome, (_RunCancelled, asyncio.CancelledError)
                ):
                    raise outcome
            finally:
                self.tasks.discard(task)


# ------------------------------------------------------------------
# Tool calls
# ------------------------------------------------------------------


def _tool_call_error(tool_use: ToolUseBlock, stop_reason: StopReason | None) -> str | None:
    """Return the error output for a tool call the response did not deliver whole, else ``None``."""

    meta = tool_use.get("meta", {})
    if stop_reason == "length":
        return "error: tool call was truncated by the output token limit and was not executed"
    if meta.get("invalid_input") is True:
        return "\n".join(
            [
                f"error: invalid arguments for {tool_use['name']} and the call was not executed.",
                f"parse error: {meta.get('parse_error')}",
                f"raw arguments: {meta.get('raw_arguments')}",
            ]
        )
    if stop_reason not in {"stop", "tool_use"}:
        return "error: provider response did not complete the tool call and it was not executed"
    return None


class _NestedGate:
    """Orders the nested calls of one tool call as the loop orders the model's own:
    parallel-safe calls overlap, any other call runs alone."""

    def __init__(self) -> None:
        self._shared = 0
        self._exclusive = False
        self._waiters: list[asyncio.Future[None]] = []

    @asynccontextmanager
    async def hold(self, *, shared: bool) -> AsyncGenerator[None, None]:
        while self._exclusive or (self._shared and not shared):
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            await waiter
        if shared:
            self._shared += 1
        else:
            self._exclusive = True
        try:
            yield
        finally:
            if shared:
                self._shared -= 1
            else:
                self._exclusive = False
            waiters, self._waiters = self._waiters, []
            for waiter in waiters:
                if not waiter.done():
                    waiter.set_result(None)


@dataclass
class _NestedCalls:
    """The calls one tool call made through its context. They end with it."""

    gate: _NestedGate = field(default_factory=_NestedGate)
    tasks: set[asyncio.Task[ToolExecutionResult]] = field(default_factory=set)
    count: int = 0
    closed: bool = False

    async def end(self) -> None:
        """Refuse further calls, give up the ones still running and wait for them."""

        self.closed = True
        for task in self.tasks:
            task.cancel()
        await _finish_task(asyncio.gather(*self.tasks, return_exceptions=True))


_LIVE_OUTPUT_OMISSION = "[live output omitted]"
# Bound on pending live output per tool call; the overflow is replaced by
# _LIVE_OUTPUT_OMISSION rather than blocking the tool.
_LIVE_OUTPUT_MAX_BYTES = 50 * 1024


class _ToolOutputBuffer:
    """Thread-safe bounded buffer for live tool output.

    Text is bounded; metadata is kept whole, only its latest value.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._event = asyncio.Event()
        self._lock = threading.Lock()
        self._pending = bytearray()
        self._metadata: dict[str, Any] | None = None
        self._omitted = False
        self._finished = False
        self._notified = False
        self._at_line_boundary = True

    def append(self, delta: str = "", /, *, metadata: dict[str, Any] | None = None) -> None:
        if not delta and metadata is None:
            return
        with self._lock:
            if self._finished:
                return
            if metadata is not None:
                self._metadata = metadata
            self._pending.extend(delta.encode("utf-8"))
            excess = len(self._pending) - _LIVE_OUTPUT_MAX_BYTES
            if excess > 0:
                del self._pending[:excess]
                self._omitted = True
            if self._notified:
                return
            self._notified = True
        self._loop.call_soon_threadsafe(self._event.set)

    def finish(self) -> None:
        with self._lock:
            self._finished = True
            if self._notified:
                return
            self._notified = True
        self._loop.call_soon_threadsafe(self._event.set)

    async def get(self) -> tuple[str, dict[str, Any] | None] | None:
        """The text and metadata appended since the last call; ``None`` once
        finished and drained."""

        await self._event.wait()
        with self._lock:
            pending = self._pending.decode("utf-8", errors="ignore")
            metadata = self._metadata
            omitted = self._omitted
            finished = self._finished
            self._pending.clear()
            self._metadata = None
            self._omitted = False
            self._notified = False
            self._event.clear()
            resignal = bool((pending or metadata is not None) and finished)
            if resignal:
                self._notified = True

            if pending and omitted:
                separator = "" if self._at_line_boundary else "\n"
                pending = f"{separator}{_LIVE_OUTPUT_OMISSION}\n{pending}"
            if pending:
                self._at_line_boundary = pending.endswith("\n")

        if resignal:
            self._event.set()
        if pending or metadata is not None:
            return pending, metadata
        return None if finished else ("", None)


# ------------------------------------------------------------------
# Turn state
# ------------------------------------------------------------------


@dataclass
class _StreamedResponse:
    """One provider response as it streams: visible output so far and thinking times."""

    # Consecutive deltas of one block type, kept to persist an interrupted stream.
    parts: list[tuple[Literal["thinking", "text"], list[str]]] = field(default_factory=list)
    message: ConversationMessage | None = None
    # Thinking is timed from its first delta until the model goes on to something else.
    thinking_started_at: float | None = None
    thinking_ms: list[int] = field(default_factory=list)

    def add(self, block_type: Literal["thinking", "text"], text: str) -> None:
        if block_type == "thinking" and self.thinking_started_at is None:
            self.thinking_started_at = time.monotonic()
        if self.parts and self.parts[-1][0] == block_type:
            self.parts[-1][1].append(text)
        else:
            self.parts.append((block_type, [text]))

    def end_thinking(self) -> ReasoningDoneEvent | None:
        """End the thinking under way, if any; return its ``reasoning_done`` event."""

        if self.thinking_started_at is None:
            return None
        duration_ms = max(0, int((time.monotonic() - self.thinking_started_at) * 1000))
        self.thinking_started_at = None
        self.thinking_ms.append(duration_ms)
        return ReasoningDoneEvent(duration_ms=duration_ms)

    def stamp_thinking(self, content: list[ContentBlock]) -> None:
        """Record each thinking time on the last of the consecutive blocks it covers."""

        runs = [list(run) for block_type, run in groupby(content, lambda b: b["type"]) if block_type == "thinking"]
        for run, duration_ms in zip(runs, self.thinking_ms, strict=False):
            run[-1]["meta"] = run[-1].get("meta", {}) | {"duration_ms": duration_ms}

    def partial_content(self) -> list[ContentBlock]:
        content: list[ContentBlock] = [
            thinking_block("".join(texts)) if block_type == "thinking" else text_block("".join(texts))
            for block_type, texts in self.parts
        ]
        self.stamp_thinking(content)
        return content


@dataclass
class _TurnSegment:
    """Usage, cost and elapsed time since the user record that opened this part of the turn."""

    start: ConversationMessage
    usage: Usage = field(default_factory=Usage)
    cost: Cost | None = None

    def add(self, record: ConversationMessage) -> None:
        """Count one committed request record: an assistant message or a compact marker."""

        self.usage = add_usage(self.usage, record["meta"].get("usage") or {})
        self.cost = add_cost(self.cost, record["meta"].get("cost"))

    def usage_event(self, context_tokens: int | None, record: ConversationMessage) -> UsageEvent:
        """Report the segment so far, timed up to the committed ``record``."""

        return UsageEvent(
            context_tokens=context_tokens,
            turn_usage=self.usage.copy(),
            turn_cost=self.cost.copy() if self.cost is not None else None,
            turn_duration_ms=_turn_elapsed_ms(self.start, record),
        )


def _created_at(message: ConversationMessage) -> datetime | None:
    raw = message.get("meta", {}).get("created_at")
    if raw is None:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _with_date_notices(messages: list[ConversationMessage]) -> list[ConversationMessage]:
    """Put a ``<current_date>`` notice at the head of each user message dated later than the last notice.

    A message's date is the local date of its commit stamp. Tool results carry
    no notice: one next to them would start a new user turn inside the tool
    loop. The notices are derived from the stamps, so every request repeats the
    earlier ones in the same place.
    """

    dated: list[ConversationMessage] = []
    latest = ""
    for message in messages:
        if message["role"] == "user" and all(block["type"] != "tool_result" for block in message["content"]):
            created = _created_at(message)
            day = created.astimezone().date().isoformat() if created else ""
            # Only a later date: a compact summary is stamped after the tail that follows it.
            if day > latest:
                latest = day
                notice = text_block(f"<current_date>{day}</current_date>")
                message = message | {"content": [notice, *message["content"]]}
        dated.append(message)
    return dated


def _turn_elapsed_ms(turn_start: ConversationMessage, record: ConversationMessage) -> int | None:
    """Elapsed time between two committed records, read from their stamps.

    Subtracting the stamps rather than keeping a separate clock is what makes
    the streamed value equal the one a reloaded session derives from JSONL.
    """

    started = _created_at(turn_start)
    ended = _created_at(record)
    if started is None or ended is None:
        return None
    return max(0, int((ended - started).total_seconds() * 1000))
