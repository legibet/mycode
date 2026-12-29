"""Renderables for the terminal CLI and the per-turn event renderer."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.spinner import Spinner
from rich.style import Style
from rich.table import Table
from rich.text import Text

from mycode.agent import Agent
from mycode.events import (
    CancelledEvent,
    CompactEvent,
    ErrorEvent,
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
from mycode.messages import ConversationMessage, TextBlock, ToolResultBlock, ToolUseBlock
from mycode_cli.background import job_id
from mycode_cli.sessions import DEFAULT_SESSION_TITLE, SessionInfo, SessionTotals, display_text

from .markdown import Chunk, MarkdownBlock, MarkdownStream
from .terminal import Terminal
from .theme import (
    ACCENT,
    ERROR,
    ERROR_MARKER,
    MARKDOWN_THEME,
    MUTED,
    PENDING_MARKER,
    PROMPT_CHAR,
    SUCCESS,
    THINKING,
    THINKING_SYMBOL,
    TOOL_MARKER,
    TOOL_NAME,
    WARNING,
)

# Console for output outside the interactive application (errors, session list).
console = Console(highlight=False, markup=False, theme=MARKDOWN_THEME)

_TOOL_OUTPUT_MAX_LINES = 5
# Characters kept of one line in a tool result or a background job card.
_RESULT_LINE_MAX_CHARS = 500
# The spinner frame and the space rich puts after it.
_SPINNER_CELLS = 2
# Reasoning text kept for the rolling one-line preview.
_REASONING_KEEP_CHARS = 1000
# Delay that coalesces streamed text deltas into one commit and redraw.
_TEXT_TICK_SECONDS = 0.05

# Built-in tools: display name and the argument shown as the one-line preview.
_BUILTIN_TOOLS: dict[str, tuple[str, str]] = {
    "read": ("Read", "path"),
    "write": ("Write", "path"),
    "edit": ("Edit", "path"),
    "bash": ("Bash", "command"),
    "webfetch": ("WebFetch", "url"),
    "websearch": ("WebSearch", "query"),
    "agent": ("Agent", "description"),
    "python": ("Python", "description"),
    "search_tools": ("SearchTools", "query"),
}
# MCP tools are named ``mcp__<server>__<tool>``.
_MCP_PREFIX = "mcp__"

# Notices bash appends to its output as separate paragraphs (docs/tools.md).
_BASH_NOTICES = ("[Output truncated:", "[Command timed out", "[exit code:", "error: cancelled")
# The paragraph the agent tool appends to a completed reply for the model.
_AGENT_NOTICE = "[Agent "

# CSI, OSC, and two-character escape sequences in tool output.
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")


# -- Static renderables ----------------------------------------------------------


def shorten(value: str, width: int) -> str:
    """Collapse whitespace to single spaces and cut to ``width`` terminal cells with an ellipsis."""

    text = Text(" ".join(value.split()))
    text.truncate(width, overflow="ellipsis")
    return text.plain


def _last_cells(value: str, width: int) -> str:
    """Return the end of ``value`` that fits ``width`` terminal cells, with a leading ellipsis when cut."""

    if cell_len(value) <= width:
        return value
    start, cells = len(value), 1
    while start and cells + cell_len(value[start - 1]) <= width:
        start -= 1
        cells += cell_len(value[start])
    return "…" + value[start:]


def _display_line(line: str) -> str:
    """Return a tool output line as a terminal shows it: escapes removed, only the text after the last ``\\r``."""

    return _ANSI_ESCAPE.sub("", line).rstrip("\r").rsplit("\r", 1)[-1]


def _split_notices(output: str) -> tuple[str, list[str]]:
    """Split the notices bash appends as separate paragraphs off ``output``; return the rest and the notices."""

    paragraphs = output.split("\n\n")
    notices: list[str] = []
    while paragraphs and paragraphs[-1].startswith(_BASH_NOTICES):
        notices.insert(0, paragraphs.pop())
    return "\n\n".join(paragraphs), notices


def _result_status(output: str, *, is_error: bool) -> list[str]:
    """Return the result lines shown under a finished tool: bash notices, or the error of a failed tool.

    Lines of the command's own output are never picked; its last lines are shown already.
    """

    _, notices = _split_notices(output)
    if notices or not is_error:
        return notices
    # Without notices, a failed tool's output is its error message.
    return output.splitlines()[:1]


def error_line(message: str) -> Text:
    """Build the ``✕ message`` error line."""

    return Text(f"{ERROR_MARKER} {message}", style=ERROR)


def format_local_timestamp(value: str, display_format: str) -> str:
    """Format an ISO timestamp with a simple local fallback."""

    try:
        timestamp = datetime.fromisoformat(value)
        return timestamp.astimezone().strftime(display_format)
    except ValueError:
        return value[:16].replace("T", " ")


def compact_marker() -> Text:
    """Build the inline ``compacted`` divider used in stream and history views."""

    return Text("── compacted ──", style=MUTED)


def user_echo(text: str) -> Text:
    """Render submitted user text as ``❯ text`` with continuation lines indented."""

    lines = text.splitlines() or [""]
    echo = Text()
    echo.append(f"{PROMPT_CHAR} ", style=ACCENT)
    echo.append(lines[0])
    for line in lines[1:]:
        echo.append(f"\n  {line}")
    return echo


def header_lines(
    *,
    provider: str,
    model: str,
    reasoning_effort: str | None,
    session_id: str,
    resumed: SessionInfo | None,
    message_count: int,
) -> list[Text]:
    """Build the session header shown above the interactive chat; ``resumed`` is the resumed session's entry."""

    line = Text()
    line.append("mycode", style=ACCENT)
    line.append(" · ", style=MUTED)
    line.append(provider)
    line.append(" / ", style=MUTED)
    line.append(model)
    if reasoning_effort:
        line.append(" · ", style=MUTED)
        line.append(reasoning_effort, style=MUTED)
    line.append(" · ", style=MUTED)
    line.append(session_id[:8], style=MUTED)
    lines = [line]

    if resumed is not None:
        meta = Text()
        meta.append("resumed", style=MUTED)
        if resumed["title"] != DEFAULT_SESSION_TITLE:
            meta.append(" · ", style=MUTED)
            meta.append(resumed["title"], style=MUTED)
        if message_count:
            meta.append(" · ", style=MUTED)
            meta.append(f"{message_count} msgs", style=MUTED)
        lines.append(meta)
    return lines


def tool_label(name: str) -> str:
    """Return the display name of a tool: ``server: tool`` for an MCP tool."""

    if name in _BUILTIN_TOOLS:
        return _BUILTIN_TOOLS[name][0]
    server, separator, mcp_tool = name.removeprefix(_MCP_PREFIX).partition("__")
    return f"{server}: {mcp_tool}" if name.startswith(_MCP_PREFIX) and separator else name


def _title_line(
    title: str, preview: str, width: int, *, keep_end: bool = False, title_style: Style = TOOL_NAME
) -> Text:
    """Build ``Title  preview`` in at most ``width`` cells; only the preview is shortened.

    ``keep_end`` cuts the preview at its start instead, so a path keeps its file name.
    """

    # Styles go on spans: a base style would carry over to everything appended after it.
    text = Text().append(title, style=title_style)
    room = width - text.cell_len - 2
    if room > 1 and preview:
        text.append(f"  {_last_cells(preview, room) if keep_end else shorten(preview, room)}", style=MUTED)
    return text


def _tool_title(
    name: str, args: dict[str, Any], width: int, *, suffix: Text | None = None, name_style: Style = TOOL_NAME
) -> Text:
    """Build ``Name  preview  [suffix]`` on one line of ``width`` cells.

    The preview is the tool's main argument, every argument as ``key=value`` for
    an MCP tool, or the first one for other tools that are not built in.
    """

    key = _BUILTIN_TOOLS[name][1] if name in _BUILTIN_TOOLS else ""
    if name == "search_tools":
        query = str(args.get("query") or "").strip()
        module = str(args.get("module") or "").strip()
        raw = f"{module}: {query}" if module and query else module or query
    elif key:
        raw = args.get(key)
    elif name.startswith(_MCP_PREFIX):
        raw = ", ".join(
            f"{arg}={value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}"
            for arg, value in args.items()
        )
    else:
        raw = next(iter(args.values()), "")
    preview = " ".join(str(raw or "").split())
    tail = Text("  ").append_text(suffix) if suffix else Text()
    title = _title_line(
        tool_label(name), preview, width - tail.cell_len, keep_end=key == "path", title_style=name_style
    )
    return title.append_text(tail)


def _tool_header(name: str, args: dict[str, Any], width: int, *, failed: bool, metadata: dict[str, Any] | None) -> Text:
    """Build the ``● Name  preview  [suffix]`` line of a finished tool call.

    The suffix shows on success, and on a stopped subagent, whose stats still say what it did.
    """

    marker = Text(no_wrap=True, overflow="ellipsis").append(f"{TOOL_MARKER} ", style=ERROR if failed else SUCCESS)
    stopped = name == "agent" and (metadata or {}).get("status") == "cancelled"
    suffix = _tool_suffix(name, args, metadata) if not failed or stopped else None
    return marker.append_text(_tool_title(name, args, width - marker.cell_len, suffix=suffix))


def _pending_header(name: str, args: dict[str, Any], width: int) -> Text:
    """Build the ``○ Name  preview`` line of a tool call without a result yet."""

    marker = Text(no_wrap=True, overflow="ellipsis").append(f"{PENDING_MARKER} ", style=MUTED)
    return marker.append_text(_tool_title(name, args, width - marker.cell_len))


@dataclass
class _NestedCall:
    """A call made by the code of another tool call (``parent_tool_use_id``).

    ``failed`` is ``None`` while it runs.
    """

    name: str
    args: dict[str, Any]
    failed: bool | None = None
    metadata: dict[str, Any] | None = None


def _last_rows(lines: list[Text], total: int, rows: int, noun: str) -> list[Text]:
    """At most ``rows`` rows: the end of ``lines``, the last of ``total``, after a count of those left out."""

    if rows <= 0:
        return []
    keep = min(_TOOL_OUTPUT_MAX_LINES, rows)
    if total > keep:
        # One row goes to the count.
        keep = min(keep, rows - 1)
    shown = lines[-keep:] if keep else []
    hidden = total - len(shown)
    count = [Text(f"  … +{hidden} {noun}", style=MUTED)] if hidden else []
    return count + shown


def _nested_lines(calls: list[_NestedCall], width: int, rows: int = _TOOL_OUTPUT_MAX_LINES + 1) -> list[Text]:
    """Render the calls a tool call's code made as branches under its header, the last ones in at most ``rows`` rows.

    Only the header has a status marker. A branch has its name plain when the
    call succeeded, red when it failed, and dim while it runs.
    """

    shown = calls[-_TOOL_OUTPUT_MAX_LINES:]
    lines: list[Text] = []
    for index, call in enumerate(shown):
        branch = "└" if index == len(shown) - 1 else "├"
        line = Text(no_wrap=True, overflow="ellipsis").append(f"  {branch} ", style=MUTED)
        suffix = _tool_suffix(call.name, call.args, call.metadata) if call.failed is False else None
        name_style = {None: MUTED, False: Style(), True: ERROR}[call.failed]
        title = _tool_title(call.name, call.args, width - line.cell_len, suffix=suffix, name_style=name_style)
        lines.append(line.append_text(title))
    return _last_rows(lines, len(calls), rows, "calls")


def _recorded_calls(metadata: dict[str, Any] | None, width: int) -> list[Text]:
    """Render the calls a finished python call's code made, from its result metadata.

    Nested call events are not persisted; ``metadata.calls`` keeps the first
    calls and ``metadata.omitted`` counts the others.
    """

    records = (metadata or {}).get("calls") or []
    calls = [_NestedCall(r["name"], r["input"], failed=r["is_error"], metadata=r.get("metadata")) for r in records]
    lines = _nested_lines(calls, width)
    if omitted := (metadata or {}).get("omitted"):
        lines.append(Text(f"  … +{omitted} calls not recorded", style=MUTED))
    return lines


def _script_result(output: str, metadata: Mapping[str, Any]) -> list[Text]:
    """Render the result of a python run: the last lines of what its code printed, then the error of a failed run.

    The rest of the output is written for the model; the call lines show the calls it lists.
    """

    lines = _output_tail(output[: metadata["printed"]])
    if error := metadata.get("error"):
        lines.append(Text(f"  {_display_line(str(error))[:_RESULT_LINE_MAX_CHARS]}", style=ERROR))
    return lines


def _job_blocks(message: ConversationMessage) -> list[TextBlock]:
    """Return the background job notification blocks of a user message."""

    return [block for block in message["content"] if block["type"] == "text" and job_id(block)]


def _output_tail(output: str) -> list[Text]:
    """Render the last lines of a tool's output, after a count of the lines left out."""

    lines = [line for line in output.split("\n") if line.strip() and line != "(empty)"]
    tail: list[Text] = []
    if len(lines) > _TOOL_OUTPUT_MAX_LINES:
        tail.append(Text(f"  … +{len(lines) - _TOOL_OUTPUT_MAX_LINES} lines", style=MUTED))
        lines = lines[-_TOOL_OUTPUT_MAX_LINES:]
    tail.extend(Text(f"  {_display_line(line)[:_RESULT_LINE_MAX_CHARS]}", style=MUTED) for line in lines)
    return tail


def _agent_reply(output: str) -> list[Text]:
    """Render a subagent's reply: its last lines, then the error of a turn that did not complete.

    The notice the ``agent`` tool appends for the model is left out; the header's stats carry it.
    """

    paragraphs = output.split("\n\n")
    if paragraphs[-1].startswith(_AGENT_NOTICE):
        paragraphs.pop()
    error = paragraphs.pop() if paragraphs and paragraphs[-1].startswith("error: ") else None
    lines = _output_tail("\n\n".join(paragraphs))
    if error is not None:
        lines.append(Text(f"  {_display_line(error)[:_RESULT_LINE_MAX_CHARS]}", style=ERROR))
    return lines


def agent_stats(stats: Mapping[str, Any]) -> str:
    """Format a subagent turn's stats as ``12 tools · 45s · $0.03``, leaving out missing parts.

    ``stats`` is the ``agent`` tool's result metadata, a job's meta, or ``agent.json``'s ``last``.
    """

    parts: list[str] = []
    if isinstance(calls := stats.get("tool_calls"), int):
        parts.append(f"{calls} tool{'' if calls == 1 else 's'}")
    if isinstance(duration_ms := stats.get("duration_ms"), int):
        parts.append(f"{round(duration_ms / 1000)}s")
    if (cost := stats.get("cost")) is not None:
        parts.append(_format_cost(cost["total"]))
    return " · ".join(parts)


def job_lines(block: TextBlock, width: int) -> list[Text]:
    """Render a finished background job: its header, then the output or reply tail.

    A command's header is ``● Background finished  label  exit N``, a subagent's
    ``● Agent finished  label  stats`` (``Agent stopped`` or ``Agent failed``
    when it did not complete). It names the event rather than the tool, so it
    does not read as a second call.
    """

    job = block["meta"]["job"]
    # The text is the header, a blank line, then the output or reply.
    _, _, body = block["text"].partition("\n\n")
    if job["name"] == "agent":
        title = {"cancelled": "Agent stopped", "failed": "Agent failed"}.get(job["status"], "Agent finished")
        failed = job["status"] != "completed"
        stats = agent_stats(job)
        tail = Text(f"  {stats}", style=MUTED) if stats else Text()
        output_lines = _agent_reply(body)
    else:
        title = "Background finished"
        exit_code = job["exit_code"]
        failed = exit_code != 0
        tail = Text(f"  exit {exit_code}", style=ERROR if failed else MUTED)
        output, notices = _split_notices(body)
        output_lines = [
            *_output_tail(output),
            *(Text(f"  {_display_line(notice)[:_RESULT_LINE_MAX_CHARS]}", style=MUTED) for notice in notices),
        ]
    marker = Text(no_wrap=True, overflow="ellipsis").append(f"{TOOL_MARKER} ", style=ERROR if failed else SUCCESS)
    header = marker.append_text(_title_line(title, job["label"], width - marker.cell_len - tail.cell_len))
    return [header.append_text(tail), *output_lines]


# One piece of a turn in the history preview: user text, assistant markdown, a
# background job card, a tool call with its result (if any), or the compacted divider.
type _HistoryPart = (
    tuple[Literal["user", "text"], str]
    | tuple[Literal["job"], TextBlock]
    | tuple[Literal["tool"], ToolUseBlock, ToolResultBlock | None]
    | tuple[Literal["compact"]]
)


def _history_turns(messages: list[ConversationMessage]) -> list[list[_HistoryPart]]:
    """Return the readable conversation turns."""

    turns: list[list[_HistoryPart]] = []
    results = {
        block["tool_use_id"]: block
        for message in messages
        if message["role"] == "user"
        for block in message["content"]
        if block["type"] == "tool_result"
    }

    for message in messages:
        role = message["role"]

        if role == "compact":
            turns.append([("compact",)])
            continue

        parts: list[_HistoryPart] = []
        if role == "user":
            # display_text keeps payload blocks out of the readable history
            # preview; background results print as tools.
            parts.extend(("job", block) for block in _job_blocks(message))
            if text := display_text(message):
                parts.append(("user", text))
            if parts:
                turns.append(parts)
            continue

        for block in message["content"]:
            if block["type"] == "text":
                if text := block["text"].strip():
                    parts.append(("text", text))
            elif block["type"] == "tool_use":
                parts.append(("tool", block, results.get(block["id"])))

        if not parts:
            continue
        if not turns:
            turns.append([])
        turns[-1].extend(parts)

    return turns


def history_preview(messages: list[ConversationMessage], *, width: int) -> list[RenderableType]:
    """Build the recent-turns preview printed for resumed sessions; empty when there is nothing to show."""

    lines = _history_lines(_history_turns(messages)[-3:], width)
    return [Text("recent", style=MUTED), *lines] if lines else []


def agent_transcript(description: str, messages: list[ConversationMessage], *, width: int) -> list[RenderableType]:
    """Build a subagent's whole transcript between ``── Agent: description ──`` and ``── end ──`` rules."""

    lines = _history_lines(_history_turns(messages), width) or [Text(), Text("no messages", style=MUTED)]
    return [Text(f"── Agent: {description} ──", style=MUTED), *lines, Text(), Text("── end ──", style=MUTED)]


def _history_lines(turns: list[list[_HistoryPart]], width: int) -> list[RenderableType]:
    """Render history turns, each after a blank line."""

    lines: list[RenderableType] = []
    for turn in turns:
        lines.append(Text())
        for part in turn:
            match part:
                case ("user", text):
                    lines.append(user_echo(text))
                case ("text", text):
                    lines.append(MarkdownBlock(text))
                case ("job", block):
                    lines.extend(job_lines(block, width))
                case ("tool", call, result) if result is not None:
                    metadata = result.get("metadata")
                    lines.append(
                        _tool_header(call["name"], call["input"], width, failed=result["is_error"], metadata=metadata)
                    )
                    if call["name"] == "python":
                        lines.extend(_recorded_calls(metadata, width))
                case ("tool", call, _):
                    # Still running: its result is not in the history yet.
                    lines.append(_pending_header(call["name"], call["input"], width))
                case ("compact",):
                    lines.append(compact_marker())
    return lines


def session_list_table(
    sessions: list[SessionInfo],
    *,
    include_cwd: bool = False,
    heading: str = "sessions",
) -> list[RenderableType]:
    """Build the saved-session listing: a heading and a compact table."""

    if not sessions:
        return [Text("no sessions found", style=MUTED)]

    title_limit = 32 if include_cwd else 48

    table = Table(box=None, show_header=False, padding=(0, 2, 0, 0), expand=False)
    table.add_column(no_wrap=True)  # index
    table.add_column(no_wrap=True)  # session id
    table.add_column(no_wrap=True)  # timestamp
    table.add_column()  # title
    if include_cwd:
        table.add_column()  # cwd

    for index, session in enumerate(sessions, start=1):
        row: list[RenderableType] = [
            Text(str(index), style=MUTED),
            Text(session["id"][:12], style=MUTED),
            Text(format_local_timestamp(session["updated_at"], "%Y-%m-%d %H:%M"), style=MUTED),
            Text(shorten(session["title"], title_limit)),
        ]
        if include_cwd:
            row.append(Text(shorten(session["cwd"], 32), style=MUTED))
        table.add_row(*row)

    return [Text(f"{heading} ({len(sessions)})", style=MUTED), Text(), table]


def _format_cost(cost: float) -> str:
    """Format a USD amount for the stats line; keep sub-cent values readable."""

    return f"${cost:.4f}" if 0 < cost < 0.01 else f"${cost:.2f}"


def _tool_suffix(name: str, args: dict[str, Any], metadata: dict[str, Any] | None) -> Text | None:
    """Build the inline suffix shown after a successful tool's preview.

    Edit stats read from backend metadata so TUI and web display identical
    ``+N −M`` counts.
    """

    parts = Text()

    if name == "edit":
        added = (metadata or {}).get("added_lines")
        removed = (metadata or {}).get("removed_lines")
        if isinstance(added, int) and isinstance(removed, int):
            parts.append(f"+{added}", style=SUCCESS)
            parts.append(f" −{removed}", style=ERROR)
    elif name == "read":
        offset = args.get("offset")
        limit = args.get("limit")
        if isinstance(offset, int) and isinstance(limit, int):
            parts.append(f":{offset}-{offset + limit}", style=MUTED)
        elif isinstance(offset, int):
            parts.append(f":{offset}", style=MUTED)
        elif isinstance(limit, int):
            parts.append(f":1-{limit}", style=MUTED)
    elif name == "write":
        content = args.get("content")
        if isinstance(content, str):
            lines = content.count("\n") + 1
            parts.append(f"({lines} lines)", style=MUTED)
    elif name in ("bash", "agent") and (metadata or {}).get("background"):
        parts.append("background", style=MUTED)
    elif name == "agent" and metadata:
        parts.append(agent_stats(metadata), style=MUTED)

    return parts if parts.plain else None


# -- Turn renderer ---------------------------------------------------------------


@dataclass
class _RunningTool:
    """A tool call in the tail: its last complete output lines, the unfinished line, the complete
    line count, and the calls its code made, by call id in call order."""

    name: str
    args: dict[str, Any]
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=_TOOL_OUTPUT_MAX_LINES))
    line: str = ""
    line_count: int = 0
    calls: dict[str, _NestedCall] = field(default_factory=dict)

    def feed(self, delta: str) -> None:
        *complete, self.line = (self.line + delta).split("\n")
        self.lines.extend(complete)
        self.line_count += len(complete)

    def output(self, rows: int = _TOOL_OUTPUT_MAX_LINES + 1) -> list[Text]:
        """At most ``rows`` rows: the last output lines, after a count of the lines left out."""

        lines = [*self.lines, self.line] if self.line else [*self.lines]
        texts = [Text(f"  {_display_line(line)}", style=MUTED, no_wrap=True, overflow="ellipsis") for line in lines]
        return _last_rows(texts, self.line_count + bool(self.line), rows, "lines")


class TurnRenderer:
    """Render one assistant turn from agent events: reasoning, markdown text, tools, and stats.

    Finished output is printed to the terminal scrollback; the unfinished part
    (spinner, current markdown block, or running tool) lives in the terminal tail.
    """

    def __init__(
        self,
        terminal: Terminal,
        *,
        model: str,
        context_window: int | None,
        session_base: SessionTotals | None = None,
        on_user_message: Callable[[ConversationMessage], None] | None = None,
    ) -> None:
        self._terminal = terminal
        self._model = model
        self._context_window = context_window
        # Session totals before the current segment; a delivered steer starts a new one.
        self._session_base = session_base or SessionTotals()
        self._on_user_message = on_user_message
        # One spinner for the whole turn keeps its animation continuous across phases.
        self._spinner = Spinner("dots", style=MUTED)
        # Whether anything was printed this turn; blocks after the first get a blank line before them.
        self._printed = False
        # Whether the last printed block is a tool; consecutive tools are not separated.
        self._last_tool = False
        # Reasoning phase
        self._reasoning_text = ""
        self._thinking_start_time: float | None = None
        # Text phase
        self._stream = MarkdownStream()
        self._text_active = False
        self._tick: asyncio.Task[None] | None = None
        # Tool phase: the running tools by call id, in call order, and the
        # running nested calls by call id, each with the row it shows under.
        self._tools: dict[str, _RunningTool] = {}
        self._nested: dict[str, _RunningTool] = {}
        # Stats reported by the agent's `usage` event for the latest request.
        self._stats: UsageEvent | None = None

    async def render(
        self,
        agent: Agent,
        message: str | ConversationMessage,
    ) -> CancelledEvent | ErrorEvent | None:
        """Stream one assistant turn to the terminal; return the cancel or error it ended on, ``None`` when it completed."""

        ended: ErrorEvent | None = None
        self._show_spinner(Text())
        try:
            async with aclosing(agent.achat(message)) as stream:
                async for event in stream:
                    match event:
                        case ReasoningEvent():
                            self._reasoning(event)
                        case ReasoningDoneEvent():
                            self._end_reasoning(event.duration_ms)
                        case TextEvent():
                            self._text(event)
                        case ToolStartEvent():
                            self._tool_start(event)
                        case ToolOutputEvent():
                            self._tool_output(event)
                        case ToolDoneEvent():
                            self._tool_done(event)
                        case RetryEvent():
                            self._retry(event)
                        case UsageEvent():
                            self._stats = event
                        case CompactEvent():
                            self._compact()
                        case UserMessageEvent():
                            self._user_message(event)
                        case CancelledEvent():
                            self._cancel()
                            return event
                        case ErrorEvent():
                            ended = event
                            self._error(event)
            self._finish()
            return ended
        finally:
            self._cancel_tick()
            self._terminal.set_tail(None)

    def print_block(self, *renderables: RenderableType) -> None:
        """Print a block from outside the event stream, such as a decided tool review."""

        self._print(*renderables)

    # -- Event handlers ------------------------------------------------------

    def _reasoning(self, event: ReasoningEvent) -> None:
        """Show a spinner with a rolling preview of the reasoning so far."""

        self._end_text()
        if self._thinking_start_time is None:
            self._thinking_start_time = time.monotonic()
        self._reasoning_text = (self._reasoning_text + event.delta)[-_REASONING_KEEP_CHARS:]

        content = " ".join(self._reasoning_text.split())
        preview = _last_cells(content, self._terminal.width - _SPINNER_CELLS) if content else "thinking…"
        self._show_spinner(Text(preview, style=THINKING))

    def _text(self, event: TextEvent) -> None:
        """Feed streamed text to the markdown stream; commits happen on a short coalescing tick."""

        self._end_reasoning()
        self._text_active = True
        self._stream.feed(event.delta)
        if self._tick is None:
            self._tick = asyncio.get_running_loop().create_task(self._text_tick())

    def _tool_start(self, event: ToolStartEvent) -> None:
        """Show a running tool in the tail; it reaches the scrollback once it finishes.

        A nested call becomes a line under the row of the top-level call it belongs to.
        """

        tool_call = event.tool_call
        if event.parent_tool_use_id is not None:
            row = self._tools.get(event.parent_tool_use_id) or self._nested.get(event.parent_tool_use_id)
            if row is not None:
                row.calls[tool_call["id"]] = _NestedCall(tool_call["name"], tool_call["input"])
                self._nested[tool_call["id"]] = row
                self._show_tools()
            return
        self._end_phase()
        self._tools[tool_call["id"]] = _RunningTool(tool_call["name"], tool_call["input"])
        self._show_tools()

    def _tool_output(self, event: ToolOutputEvent) -> None:
        # A nested call shows only its header line.
        if event.parent_tool_use_id is not None:
            return
        self._tools[event.tool_use_id].feed(event.output)
        self._show_tools()

    def _tool_done(self, event: ToolDoneEvent) -> None:
        """Print the finished tool: its header, its nested calls, last output lines, and result status.

        Parallel tools print in the order they finish; the others stay in the tail.
        """

        metadata = event.metadata or {}
        # A blocking subagent's spend, which only its result metadata carries, counts
        # in the session at once; a background one's at the next load.
        self._session_base = self._session_base.add(metadata.get("usage"), metadata.get("cost"))
        if event.parent_tool_use_id is not None:
            row = self._nested.pop(event.tool_use_id, None)
            if row is not None:
                call = row.calls[event.tool_use_id]
                call.failed, call.metadata = event.is_error, event.metadata
                self._show_tools()
            return

        tool = self._tools.pop(event.tool_use_id)
        # The row is printed now: anything its calls still send has nowhere to go.
        self._nested = {call_id: row for call_id, row in self._nested.items() if row is not tool}
        calls = _nested_lines(list(tool.calls.values()), self._terminal.width)
        if tool.name == "agent":
            # The reply replaces the summary lines; a background start has none yet.
            body = [] if metadata.get("background") else _agent_reply(event.output)
        elif tool.name == "python" and event.metadata and "printed" in event.metadata:
            # The final output, not the live one: it ends with the code's last value or its error.
            body = _script_result(event.output, event.metadata)
        else:
            style = ERROR if event.is_error else MUTED
            body = [
                *tool.output(),
                *(
                    Text(f"  {_display_line(line)[:_RESULT_LINE_MAX_CHARS]}", style=style)
                    for line in _result_status(event.output, is_error=event.is_error)
                ),
            ]
        self._print(
            _tool_header(tool.name, tool.args, self._terminal.width, failed=event.is_error, metadata=event.metadata),
            *calls,
            *body,
            joined=self._last_tool,
        )
        self._last_tool = True
        if self._tools:
            self._show_tools()
        else:
            # Waiting for the next model response.
            self._show_spinner(Text())

    def _retry(self, event: RetryEvent) -> None:
        """Show the retry status in the tail until the next event replaces it."""

        # The failed attempt's thinking showed no text and is discarded with it.
        self._thinking_start_time = None
        self._show_spinner(Text(f"retry {event.attempt}/{event.max_attempts} · {event.reason}", style=WARNING))

    def _compact(self) -> None:
        self._end_phase()
        self._print(compact_marker())
        self._show_spinner(Text())

    def _user_message(self, event: UserMessageEvent) -> None:
        """Close the segment a delivered steer ends and show the steer; the turn goes on.

        Background results print like finished tools; the user's text, when
        there is any, is echoed with a ``steer`` tag.
        """

        message = event.message
        self._finish()
        for block in _job_blocks(message):
            self._print(*job_lines(block, self._terminal.width), joined=self._last_tool)
            self._last_tool = True
        if text := display_text(message):
            echo = user_echo(text)
            echo.append("  steer", style=MUTED)
            self._print(echo)
        if self._stats is not None:
            self._session_base = self._session_base.add(self._stats.turn_usage, self._stats.turn_cost)
            self._stats = None
        if self._on_user_message is not None:
            self._on_user_message(message)
        self._show_spinner(Text())

    def _error(self, event: ErrorEvent) -> None:
        self._end_phase()
        self._print(error_line(event.message))

    def _cancel(self) -> None:
        self._end_phase()
        self._print(Text("cancelled", style=MUTED))

    def _finish(self) -> None:
        """Flush the current segment and print its stats line."""

        self._end_phase()
        context_tokens = self._stats.context_tokens if self._stats else None
        parts: list[str] = []
        if context_tokens:
            usage_text = f"{context_tokens:,} tokens"
            if self._context_window:
                usage_text += f" ({round(context_tokens * 100 / self._context_window)}%)"
            parts.append(usage_text)
        session_cost = self._session_base.add(None, self._stats.turn_cost if self._stats else None).cost
        if session_cost is not None:
            parts.append(_format_cost(session_cost["total"]))
        if parts:
            self._print(Text(" · ".join([self._model, *parts]), style=MUTED))

    # -- Internal helpers ----------------------------------------------------

    def _print(self, *renderables: RenderableType, joined: bool = False) -> None:
        """Print one block, after a blank line unless it is the first or ``joined`` to the previous one."""

        if self._printed and not joined:
            self._terminal.print()
        self._terminal.print(*renderables)
        self._printed = True
        self._last_tool = False

    def _set_tail(self, renderable: RenderableType, *, joined: bool = False) -> None:
        """Show the next block in the tail, spaced as it will be once printed."""

        self._terminal.set_tail(Group(Text(), renderable) if self._printed and not joined else renderable)

    def _show_spinner(self, text: Text) -> None:
        self._spinner.text = text
        self._set_tail(self._spinner)

    def _show_tools(self) -> None:
        """Show the running tools in call order: every title first, then output in the rows left.

        The terminal shows the last lines of a tall tail, so the rows leave room for the blank
        line before it; titles that still do not fit collapse into a count.
        """

        joined = self._last_tool
        rows = self._terminal.tail_height - (0 if joined or not self._printed else 1)
        tools = list(self._tools.values())
        hidden = 0
        if len(tools) > rows:
            hidden = len(tools) - (rows - 1)
            tools = tools[: rows - 1]
        output_rows = rows - len(tools) - bool(hidden)
        renderables: list[RenderableType] = []
        for tool in tools:
            title = _tool_title(tool.name, tool.args, self._terminal.width - _SPINNER_CELLS)
            spinner = Spinner("dots", text=title, style=MUTED)
            # The turn spinner's start time keeps every tool spinner in step with it.
            spinner.start_time = self._spinner.start_time
            calls = _nested_lines(list(tool.calls.values()), self._terminal.width, output_rows)
            output_rows -= len(calls)
            output = tool.output(output_rows)
            output_rows -= len(output)
            renderables += [spinner, *calls, *output]
        if hidden:
            renderables.append(Text(f"  … +{hidden} running", style=MUTED))
        self._set_tail(Group(*renderables), joined=joined)

    def _end_phase(self) -> None:
        self._end_reasoning()
        self._end_text()

    def _end_reasoning(self, duration_ms: int | None = None) -> None:
        """Collapse an active reasoning phase into a one-line summary.

        The duration comes from the agent's ``reasoning_done`` event; reasoning
        that ends without one (a stop mid-thought, or thinking again after text
        in the same response) is timed by the local clock.
        """

        if self._thinking_start_time is None:
            return
        if duration_ms is None:
            duration_ms = int((time.monotonic() - self._thinking_start_time) * 1000)
        self._print(Text(f"{THINKING_SYMBOL} thought · {duration_ms / 1000:.1f}s", style=THINKING))
        self._reasoning_text = ""
        self._thinking_start_time = None

    def _end_text(self) -> None:
        """Print whatever is left of an active text phase."""

        if not self._text_active:
            return
        self._text_active = False
        self._cancel_tick()
        self._print_chunks(self._stream.flush())

    def _cancel_tick(self) -> None:
        if self._tick is not None:
            self._tick.cancel()
            self._tick = None

    async def _text_tick(self) -> None:
        """Commit finished markdown to scrollback and redraw the unfinished tail."""

        await asyncio.sleep(_TEXT_TICK_SECONDS)
        self._tick = None
        # One line of the tail may go to the blank line that separates it from earlier output.
        chunks = self._stream.commit(width=self._terminal.width, height=self._terminal.tail_height - 1)
        self._print_chunks(chunks)
        tail = self._stream.tail
        if not tail:
            self._show_spinner(Text())
        else:
            self._set_tail(MarkdownBlock(tail), joined=self._stream.tail_continues)

    def _print_chunks(self, chunks: list[Chunk]) -> None:
        for chunk in chunks:
            self._print(MarkdownBlock(chunk.source), joined=chunk.continues)
