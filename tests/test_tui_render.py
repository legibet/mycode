"""Tests for the TUI renderables and the per-turn event renderer."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Sequence
from io import StringIO
from typing import Any, cast

import pytest
from conftest import TerminalHarness
from rich.console import Console
from rich.text import Text

from mycode import (
    CancelledEvent,
    ErrorEvent,
    Event,
    ReasoningDoneEvent,
    ReasoningEvent,
    TextEvent,
    ToolDoneEvent,
    ToolOutputEvent,
    ToolStartEvent,
    UsageEvent,
    UserMessageEvent,
)
from mycode.messages import ConversationMessage, TextBlock, text_block
from mycode_cli.sessions import SessionTotals
from mycode_cli.tui.render import TurnRenderer, agent_transcript, history_preview, job_lines
from mycode_cli.tui.theme import ERROR, ERROR_MARKER, MUTED, PENDING_MARKER, THINKING_SYMBOL, TOOL_MARKER


def _plain(renderables: Sequence[Any], *, width: int = 80) -> str:
    output = StringIO()
    console = Console(file=output, force_terminal=False, color_system=None, width=width)
    for renderable in renderables:
        console.print(renderable)
    return re.sub(r" +\n", "\n", output.getvalue())


def test_history_preview_renders_recent_turns() -> None:
    messages: list[ConversationMessage] = [
        {"role": "user", "content": [{"type": "text", "text": "older question"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "older answer"}]},
        {"role": "user", "content": [{"type": "text", "text": "turn one"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "answer one"}]},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "check @main.py"},
                {
                    "type": "text",
                    "text": '<file name="/tmp/main.py">\nprint(1)\n</file>',
                    "meta": {"attachment": True, "path": "/tmp/main.py"},
                },
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "text": "hidden"},
                {"type": "text", "text": "checking `foo`"},
                {"type": "tool_use", "id": "r1", "name": "read", "input": {"path": "foo.py"}},
                {"type": "tool_use", "id": "e1", "name": "edit", "input": {"path": "b.py"}},
                {"type": "text", "text": "```py\nprint(1)\n```"},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "e1",
                    "output": "ok",
                    "is_error": False,
                    "metadata": {"added_lines": 3, "removed_lines": 1},
                }
            ],
        },
        {"role": "user", "content": [{"type": "text", "text": "latest question"}]},
    ]

    rendered = _plain(history_preview(messages, width=120), width=120)
    assert "older question" not in rendered
    assert "older answer" not in rendered
    assert "hidden" not in rendered
    assert '<file name="/tmp/main.py">' not in rendered
    assert "turn one" in rendered
    assert "check @main.py" in rendered
    assert "checking foo" in rendered
    # A call without a stored result shows as pending; one with a result uses its metadata.
    assert f"{PENDING_MARKER} Read  foo.py\n" in rendered
    assert f"{TOOL_MARKER} Edit  b.py  +3 −1\n" in rendered
    assert "print(1)" in rendered
    assert "latest question" in rendered


class _EventAgent:
    """Fake agent that streams a fixed sequence of events, waiting on any ``asyncio.Event`` in between."""

    def __init__(self, steps: Sequence[Event | asyncio.Event], *, yield_each: bool = False) -> None:
        self.steps = steps
        self.yield_each = yield_each

    async def achat(self, message: str) -> AsyncIterator[Event]:
        for step in self.steps:
            if isinstance(step, asyncio.Event):
                await step.wait()
            else:
                yield step
                if self.yield_each:
                    await asyncio.sleep(0)


def _text_events(text: str, size: int = 7) -> list[Event]:
    return [TextEvent(delta=text[index : index + size]) for index in range(0, len(text), size)]


async def _render_turn(
    harness: TerminalHarness,
    events: Sequence[Event | asyncio.Event],
    *,
    yield_each: bool = False,
    model: str = "m",
    context_window: int | None = None,
    session_cost_base: float | None = None,
) -> tuple[CancelledEvent | ErrorEvent | None, str]:
    session_base = SessionTotals(cost={"total": session_cost_base}) if session_cost_base is not None else None
    renderer = TurnRenderer(harness.terminal, model=model, context_window=context_window, session_base=session_base)
    ended = await renderer.render(cast(Any, _EventAgent(events, yield_each=yield_each)), "hi")
    return ended, harness.text()


def _agent_start(call_id: str, description: str, *, background: bool = False) -> ToolStartEvent:
    args: dict[str, Any] = {"description": description, "prompt": "do it"}
    if background:
        args["background"] = True
    return ToolStartEvent(tool_call={"type": "tool_use", "id": call_id, "name": "agent", "input": args})


def _agent_metadata(
    *, status: str = "completed", tool_calls: int = 1, duration_ms: int = 1000, cost: float | None = None
) -> dict[str, Any]:
    return {
        "session_id": "1",
        "background": False,
        "status": status,
        "tool_calls": tool_calls,
        "duration_ms": duration_ms,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "cost": None if cost is None else {"total": cost},
    }


def _python_start(description: str = "Count the TODOs") -> ToolStartEvent:
    return ToolStartEvent(
        tool_call={
            "type": "tool_use",
            "id": "p1",
            "name": "python",
            "input": {"description": description, "code": "print(await read(path='a.py'))"},
        }
    )


def _nested_start(number: int, name: str, args: dict[str, Any]) -> ToolStartEvent:
    return ToolStartEvent(
        tool_call={"type": "tool_use", "id": f"p1/{number}", "name": name, "input": args}, parent_tool_use_id="p1"
    )


def _nested_done(number: int, *, is_error: bool = False, metadata: dict[str, Any] | None = None) -> ToolDoneEvent:
    return ToolDoneEvent(
        tool_use_id=f"p1/{number}",
        output="error: failed" if is_error else "ok",
        is_error=is_error,
        metadata=metadata,
        parent_tool_use_id="p1",
    )


class TestTurnRenderer:
    async def test_python_call_shows_its_description_nested_calls_and_printed_output(
        self, harness: TerminalHarness
    ) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                _python_start(),
                ToolOutputEvent(tool_use_id="p1", output="found 3\n"),
                _nested_start(1, "read", {"path": "a.py", "offset": 10, "limit": 5}),
                ToolOutputEvent(tool_use_id="p1/1", output="nested live output", parent_tool_use_id="p1"),
                _nested_done(1),
                ToolDoneEvent(
                    tool_use_id="p1", output="found 3\n3", is_error=False, metadata={"printed": 9, "error": None}
                ),
            ],
        )

        # The final output shows, so the value of the code's last expression too.
        assert f"{TOOL_MARKER} Python  Count the TODOs\n  └ Read  a.py  :10-15\n  found 3\n  3\n" in rendered
        # Nested calls are never top-level rows; the code and nested output are not shown.
        assert f"\n{TOOL_MARKER} Read" not in rendered
        assert "await read" not in rendered
        assert "nested live output" not in rendered

    async def test_interleaved_nested_calls_update_their_own_lines(self, harness: TerminalHarness) -> None:
        output = (
            'Traceback (most recent call last):\n  File "<code>", line 3\nRuntimeError: error: failed'
            '\n\nCalls made before the failure (not undone):\n  1. edit(path="b.py")\n'
            '  2. read(path="c.py") -> failed: error: failed'
        )
        _, rendered = await _render_turn(
            harness,
            [
                _python_start("Fix and check"),
                _nested_start(1, "edit", {"path": "b.py"}),
                _nested_start(2, "read", {"path": "c.py", "offset": 1, "limit": 5}),
                _nested_done(2, is_error=True),
                _nested_done(1, metadata={"added_lines": 3, "removed_lines": 1}),
                ToolDoneEvent(
                    tool_use_id="p1",
                    output=output,
                    is_error=True,
                    metadata={"printed": 0, "error": "RuntimeError: error: failed"},
                ),
            ],
        )

        # The edit succeeded (its stats show) and the read failed (no range suffix), in call order;
        # the error's last line shows, the list of calls for the model does not.
        assert (
            f"{TOOL_MARKER} Python  Fix and check\n"
            "  ├ Edit  b.py  +3 −1\n"
            "  └ Read  c.py\n"
            "  RuntimeError: error: failed\n"
        ) in rendered
        assert "Calls made" not in rendered

    async def test_running_python_call_shows_its_nested_calls_in_the_tail(self, harness: TerminalHarness) -> None:
        renderer = TurnRenderer(harness.terminal, model="m", context_window=None)
        second_started = asyncio.Event()
        agent = _EventAgent(
            [
                _python_start(),
                _nested_start(1, "bash", {"command": "rg TODO"}),
                second_started,
                _nested_start(2, "read", {"path": "a.py"}),
                _nested_done(2),
                ToolDoneEvent(
                    tool_use_id="p1", output="(no output)", is_error=False, metadata={"printed": 0, "error": None}
                ),
            ]
        )

        async def main() -> None:
            turn = asyncio.create_task(renderer.render(cast(Any, agent), "hi"))
            # The first call is the last branch until the second starts.
            await harness.wait_for(lambda: "└ Bash  rg TODO" in harness.text())
            second_started.set()
            await turn

        await harness.terminal.run(main)

        rendered = harness.text()
        assert f"{TOOL_MARKER} Python  Count the TODOs\n  ├ Bash  rg TODO\n  └ Read  a.py\n" in rendered
        assert "(no output)" not in rendered

    @pytest.mark.parametrize(
        ("name", "args", "expected"),
        [
            pytest.param(
                "mcp__github__create_issue",
                {"title": "Bug", "labels": ["x"]},
                f'{TOOL_MARKER} github: create_issue  title=Bug, labels=["x"]\n',
                id="mcp-tool",
            ),
            pytest.param(
                "search_tools",
                {"query": "issue", "module": "mcp_github"},
                f"{TOOL_MARKER} SearchTools  mcp_github: issue\n",
                id="search-tools-module-and-query",
            ),
            pytest.param(
                "search_tools",
                {"query": "", "module": "mcp_github"},
                f"{TOOL_MARKER} SearchTools  mcp_github\n",
                id="search-tools-module-only",
            ),
        ],
    )
    async def test_tool_row_formats_mcp_and_search_tools(
        self, harness: TerminalHarness, name: str, args: dict[str, Any], expected: str
    ) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(tool_call={"type": "tool_use", "id": "1", "name": name, "input": args}),
                ToolDoneEvent(tool_use_id="1", output="ok", is_error=False),
            ],
        )

        assert expected in rendered

    async def test_streamed_markdown_is_printed_once_in_order(self, harness: TerminalHarness) -> None:
        paragraphs = [f"Paragraph {index} has a few words in it." for index in range(30)]
        head = "# Title\n\n" + "\n\n".join(paragraphs) + "\n\n"
        tail = "```py\n" + "\n".join(f"value_{index} = {index}" for index in range(40)) + "\n```\n"
        release = asyncio.Event()
        renderer = TurnRenderer(harness.terminal, model="m", context_window=None)
        steps: list[Event | asyncio.Event] = [*_text_events(head), release, *_text_events(tail)]
        task = asyncio.create_task(renderer.render(cast(Any, _EventAgent(steps, yield_each=True)), "hi"))
        try:
            # Overflow blocks commit to scrollback while the stream is still open.
            await harness.wait_for(lambda: paragraphs[0] in harness.text())
        finally:
            release.set()
        ended = await task

        rendered = harness.text()
        assert ended is None
        for needle in ["Title", *paragraphs, *(f"value_{index} = {index}" for index in range(40))]:
            assert rendered.count(needle) == 1, needle
        positions = [rendered.index(needle) for needle in ["Title", paragraphs[0], paragraphs[-1], "value_39"]]
        assert positions == sorted(positions)
        # Blocks keep the single blank line between them.
        assert "Paragraph 0 has a few words in it.\n\nParagraph 1" in rendered

    async def test_thinking_collapses_into_a_summary_line(self, harness: TerminalHarness) -> None:
        ended, rendered = await _render_turn(
            harness,
            [
                ReasoningEvent(delta="Let me think"),
                ReasoningDoneEvent(duration_ms=1200),
                TextEvent(delta="answer"),
            ],
        )

        assert ended is None
        assert "Let me think" not in rendered
        assert f"{THINKING_SYMBOL} thought · 1.2s\n\nanswer" in rendered

    async def test_ended_thinking_leaves_the_tail_before_a_slow_tool_call(self, harness: TerminalHarness) -> None:
        renderer = TurnRenderer(harness.terminal, model="m", context_window=None)
        release = asyncio.Event()
        agent = _EventAgent([ReasoningEvent(delta="Let me think"), ReasoningDoneEvent(duration_ms=1200), release])

        turn = asyncio.create_task(renderer.render(cast(Any, agent), "hi"))
        await harness.wait_for(lambda: "thought · 1.2s" in harness.text() and "Let me think" not in harness.text())
        release.set()
        await turn

    async def test_tool_output_chunks_are_joined_into_lines(self, harness: TerminalHarness) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "1", "name": "bash", "input": {"command": "printf"}}
                ),
                ToolOutputEvent(tool_use_id="1", output="one\nsec"),
                ToolOutputEvent(tool_use_id="1", output="ond\nthird"),
                ToolDoneEvent(tool_use_id="1", output="one\nsecond\nthird", is_error=False),
            ],
        )

        assert f"{TOOL_MARKER} Bash  printf\n  one\n  second\n  third\n" in rendered

    async def test_tool_output_keeps_the_last_lines(self, harness: TerminalHarness) -> None:
        lines = "".join(f"line {index}\n" for index in range(8))
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(tool_call={"type": "tool_use", "id": "1", "name": "bash", "input": {"command": "seq"}}),
                ToolOutputEvent(tool_use_id="1", output=lines),
                ToolDoneEvent(tool_use_id="1", output=lines, is_error=False),
            ],
        )

        assert "  … +3 lines\n  line 3\n  line 4\n  line 5\n  line 6\n  line 7\n" in rendered
        assert "line 2" not in rendered

    async def test_tool_output_is_shown_as_a_terminal_would(self, harness: TerminalHarness) -> None:
        output = "\x1b]8;;https://x.test\x1b\\link\x1b]8;;\x1b\\\n10%\r100%\n" + "x" * 200 + "\n"
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={
                        "type": "tool_use",
                        "id": "1",
                        "name": "bash",
                        "input": {"command": "make\n  && make test"},
                    }
                ),
                ToolOutputEvent(tool_use_id="1", output=output),
                ToolDoneEvent(tool_use_id="1", output=output, is_error=False),
            ],
        )

        # One header line, escapes and overwritten progress removed, long lines cut to the width.
        assert f"{TOOL_MARKER} Bash  make && make test\n  link\n  100%\n  {'x' * 77}…\n" in rendered

    async def test_tool_header_fits_one_line_and_keeps_the_suffix(self, harness: TerminalHarness) -> None:
        path = "src/" + "deep/" * 30 + "file.py"
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "1", "name": "bash", "input": {"command": "rg -n x " * 20}}
                ),
                ToolDoneEvent(tool_use_id="1", output="", is_error=False),
                ToolStartEvent(tool_call={"type": "tool_use", "id": "2", "name": "edit", "input": {"path": path}}),
                ToolDoneEvent(
                    tool_use_id="2", output="ok", is_error=False, metadata={"added_lines": 3, "removed_lines": 1}
                ),
            ],
        )

        bash, edit = [line for line in rendered.splitlines() if line.startswith(TOOL_MARKER)]
        assert bash.endswith("…")
        # A path is cut at the front so the file name and the suffix stay visible.
        assert edit.startswith(f"{TOOL_MARKER} Edit  …")
        assert edit.endswith("deep/file.py  +3 −1")

    async def test_tool_done_shows_final_status_after_live_output(self, harness: TerminalHarness) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "1", "name": "bash", "input": {"command": "build"}}
                ),
                ToolOutputEvent(tool_use_id="1", output="started\n"),
                ToolDoneEvent(
                    tool_use_id="1",
                    output="started\n\n[Output truncated: Showing the last 50KB of output. "
                    + "Full output: /tmp/bash.log.]\n\n[Command timed out after 1s]",
                    is_error=True,
                ),
            ],
        )

        assert "[Output truncated: Showing the last 50KB of output." in rendered
        assert "/tmp/bash.log.]" in rendered
        assert "Command timed out after 1s" in rendered

    async def test_failed_command_output_is_not_repeated_as_status(self, harness: TerminalHarness) -> None:
        output = "error: could not compile `x`\n"
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "1", "name": "bash", "input": {"command": "cargo build"}}
                ),
                ToolOutputEvent(tool_use_id="1", output=output),
                ToolDoneEvent(tool_use_id="1", output=output + "\n[exit code: 101]", is_error=True),
            ],
        )

        assert "  error: could not compile `x`\n  [exit code: 101]\n" in rendered
        assert rendered.count("could not compile") == 1

    async def test_consecutive_tools_stay_together_between_text(self, harness: TerminalHarness) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                TextEvent(delta="Checking."),
                ToolStartEvent(
                    tool_call={
                        "type": "tool_use",
                        "id": "1",
                        "name": "read",
                        "input": {"path": "a.py", "offset": 10, "limit": 5},
                    }
                ),
                ToolDoneEvent(tool_use_id="1", output="x", is_error=False),
                ToolStartEvent(tool_call={"type": "tool_use", "id": "2", "name": "edit", "input": {"path": "b.py"}}),
                ToolDoneEvent(
                    tool_use_id="2",
                    output="Updated b.py",
                    is_error=False,
                    metadata={"added_lines": 3, "removed_lines": 1},
                ),
                TextEvent(delta="Done."),
            ],
        )

        assert f"Checking.\n\n{TOOL_MARKER} Read  a.py  :10-15\n{TOOL_MARKER} Edit  b.py  +3 −1\n\nDone.\n" in rendered

    async def test_parallel_tools_print_in_the_order_they_finish(self, harness: TerminalHarness) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                ToolStartEvent(
                    tool_call={"type": "tool_use", "id": "1", "name": "webfetch", "input": {"url": "https://a.test"}}
                ),
                ToolStartEvent(tool_call={"type": "tool_use", "id": "2", "name": "read", "input": {"path": "b.py"}}),
                ToolDoneEvent(tool_use_id="2", output="x", is_error=False),
                ToolDoneEvent(tool_use_id="1", output="error: timed out", is_error=True),
            ],
        )

        assert f"{TOOL_MARKER} Read  b.py\n{TOOL_MARKER} WebFetch  https://a.test\n  error: timed out\n" in rendered

    async def test_agent_call_shows_its_stats_and_reply_and_counts_its_cost(self, harness: TerminalHarness) -> None:
        reply = "\n".join(f"line {index}" for index in range(7))
        _, rendered = await _render_turn(
            harness,
            [
                _agent_start("1", "Find the config loader"),
                ToolOutputEvent(tool_use_id="1", output="Read config.py\n"),
                ToolDoneEvent(
                    tool_use_id="1",
                    output=f'{reply}\n\n[Agent 1 finished. Continue it with resume="1".]',
                    is_error=False,
                    metadata=_agent_metadata(tool_calls=12, duration_ms=45_210, cost=0.03),
                ),
                _agent_start("2", "Scan the tests", background=True),
                ToolDoneEvent(
                    tool_use_id="2",
                    output="Started agent in background: Scan the tests\nAgent id: 2",
                    is_error=False,
                    metadata={"session_id": "2", "background": True},
                ),
                UsageEvent(context_tokens=None, turn_cost={"total": 0.01}, turn_usage={}, turn_duration_ms=None),
            ],
            session_cost_base=0.40,
        )

        # The reply tail replaces the summary lines; the notice for the model is left out.
        assert (
            f"{TOOL_MARKER} Agent  Find the config loader  12 tools · 45s · $0.03\n"
            "  … +2 lines\n  line 2\n  line 3\n  line 4\n  line 5\n  line 6\n"
            f"{TOOL_MARKER} Agent  Scan the tests  background\n"
        ) in rendered
        assert "Read config.py" not in rendered
        assert "[Agent" not in rendered
        # The session total includes the blocking child's spend.
        assert "m · $0.44" in rendered

    @pytest.mark.parametrize(
        ("status", "error", "expected_header"),
        [
            pytest.param(
                "cancelled",
                "error: cancelled by the user after 2 tool calls",
                f"{TOOL_MARKER} Agent  Find the config loader  2 tools · 3s · $0.01",
                id="stopped-keeps-stats",
            ),
            pytest.param(
                "failed",
                "error: provider down",
                f"{TOOL_MARKER} Agent  Find the config loader",
                id="failed-omits-stats",
            ),
        ],
    )
    async def test_incomplete_agent_call_shows_reply_and_error(
        self, harness: TerminalHarness, status: str, error: str, expected_header: str
    ) -> None:
        _, rendered = await _render_turn(
            harness,
            [
                _agent_start("1", "Find the config loader"),
                ToolDoneEvent(
                    tool_use_id="1",
                    output=f"partial answer\n\n{error}",
                    is_error=True,
                    metadata=_agent_metadata(status=status, tool_calls=2, duration_ms=3000, cost=0.01),
                ),
            ],
        )

        assert f"{expected_header}\n  partial answer\n  {error}\n" in rendered

    async def test_running_agent_shows_its_summary_lines_in_the_tail(self, harness: TerminalHarness) -> None:
        renderer = TurnRenderer(harness.terminal, model="m", context_window=None)
        finish = asyncio.Event()
        summary = "".join(f"Read file{index}.py\n" for index in range(7))
        agent = _EventAgent(
            [
                _agent_start("1", "Find the config loader"),
                ToolOutputEvent(tool_use_id="1", output=summary),
                finish,
                ToolDoneEvent(tool_use_id="1", output="done", is_error=False, metadata=_agent_metadata()),
            ]
        )

        async def main() -> None:
            turn = asyncio.create_task(renderer.render(cast(Any, agent), "hi"))
            await harness.wait_for(lambda: "Read file6.py" in harness.text())
            finish.set()
            await turn

        await harness.terminal.run(main)

        rendered = harness.text()
        assert "Agent  Find the config loader" in rendered
        assert "… +2 lines" in rendered
        assert "Read file6.py" in rendered
        assert "Read file1.py" not in rendered

    @pytest.mark.parametrize(
        ("context_tokens", "context_window", "session_cost_base", "turn_cost", "expected"),
        [
            pytest.param(34_210, 128_000, 0.40, 0.02, "gpt-5.5 · 34,210 tokens (27%) · $0.42\n", id="context-and-cost"),
            pytest.param(None, 1_000, None, 0.02, "gpt-5.5 · $0.02\n", id="turn-only"),
            pytest.param(None, 1_000, 0.40, None, "gpt-5.5 · $0.40\n", id="history-only"),
            pytest.param(None, 1_000, None, None, "", id="all-unknown"),
        ],
    )
    async def test_finish_prints_context_and_session_cost(
        self,
        harness: TerminalHarness,
        context_tokens: int | None,
        context_window: int | None,
        session_cost_base: float | None,
        turn_cost: float | None,
        expected: str,
    ) -> None:
        usage = UsageEvent(
            context_tokens=context_tokens,
            turn_usage={},
            turn_cost={"total": turn_cost} if turn_cost is not None else None,
            turn_duration_ms=None,
        )
        _, rendered = await _render_turn(
            harness,
            [usage],
            model="gpt-5.5",
            context_window=context_window,
            session_cost_base=session_cost_base,
        )

        assert rendered == expected

    async def test_user_message_closes_the_segment_and_echoes_the_steer(self, harness: TerminalHarness) -> None:
        steer: ConversationMessage = {
            "role": "user",
            "content": [{"type": "text", "text": "use sqlite"}, {"type": "text", "text": "keep the tests"}],
            "meta": {"steer": True},
        }
        _, rendered = await _render_turn(
            harness,
            [
                TextEvent(delta="first segment"),
                UsageEvent(context_tokens=10, turn_cost={"total": 0.02}, turn_usage={}, turn_duration_ms=None),
                UserMessageEvent(message=steer),
                TextEvent(delta="second segment"),
                UsageEvent(context_tokens=20, turn_cost={"total": 0.03}, turn_usage={}, turn_duration_ms=None),
            ],
            session_cost_base=0.40,
        )

        # Each segment ends with its stats line; the session cost counts every segment once.
        assert (
            "first segment\n\nm · 10 tokens · $0.42\n\n❯ use sqlite\n\n  keep the tests  steer\n\nsecond segment\n\nm · 20 tokens · $0.45\n"
            in rendered
        )

    async def test_cancelled_event_is_a_muted_stop_not_an_error(self, harness: TerminalHarness) -> None:
        ended, rendered = await _render_turn(harness, [TextEvent(delta="partial"), CancelledEvent()])

        assert isinstance(ended, CancelledEvent)
        assert "partial\n\ncancelled\n" in rendered
        assert ERROR_MARKER not in rendered

    async def test_error_event_is_printed_and_fails_the_turn(self, harness: TerminalHarness) -> None:
        ended, rendered = await _render_turn(harness, [ErrorEvent(message="provider error")])

        assert isinstance(ended, ErrorEvent)
        assert f"{ERROR_MARKER} provider error" in rendered


def _job_block(output: str, *, exit_code: int = 1, label: str = "pytest -q") -> TextBlock:
    return text_block(
        f"Background bash finished (pid 1, exit code {exit_code}): {label}\nLog: /x.log\n\n{output}",
        meta={
            "job": {
                "id": "job_1",
                "tool_use_id": "toolu_1",
                "name": "bash",
                "label": label,
                "exit_code": exit_code,
            }
        },
    )


def _job_card(exit_code: int) -> str:
    return f"{TOOL_MARKER} Background finished  pytest -q  exit {exit_code}"


@pytest.mark.parametrize(
    ("output", "exit_code", "label", "width", "expected"),
    [
        pytest.param(
            "\n".join(f"line {index}" for index in range(8)) + "\n\n[Output truncated: see /x.log]",
            2,
            "pytest -q",
            80,
            f"{_job_card(2)}\n  … +3 lines\n  line 3\n  line 4\n  line 5\n  line 6\n  line 7\n"
            "  [Output truncated: see /x.log]\n",
            id="failed-tail-and-notice",
        ),
        pytest.param("(empty)", 0, "pytest -q", 80, f"{_job_card(0)}\n", id="empty-output"),
        pytest.param(
            "(empty)",
            0,
            "x" * 100,
            60,
            f"{TOOL_MARKER} Background finished  {'x' * 28}…  exit 0\n",
            id="long-label-shortened",
        ),
    ],
)
def test_job_lines(output: str, exit_code: int, label: str, width: int, expected: str) -> None:
    lines = job_lines(_job_block(output, exit_code=exit_code, label=label), width)

    assert lines[0].cell_len <= width
    assert _plain(lines, width=width) == expected


def _agent_job_block(reply: str, *, status: str = "completed") -> TextBlock:
    job = {
        "id": "job_1",
        "tool_use_id": "toolu_1",
        "name": "agent",
        "label": "Scan the tests",
        "session_id": "toolu_1",
        "status": status,
        "tool_calls": 12,
        "duration_ms": 45_210,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        "cost": {"total": 0.03},
    }
    return text_block(f"Agent finished: Scan the tests\n\n{reply}", meta={"job": job})


@pytest.mark.parametrize(
    ("status", "reply", "expected"),
    [
        pytest.param(
            "completed",
            "\n".join(f"line {index}" for index in range(6)),
            f"{TOOL_MARKER} Agent finished  Scan the tests  12 tools · 45s · $0.03\n"
            "  … +1 lines\n  line 1\n  line 2\n  line 3\n  line 4\n  line 5\n",
            id="completed",
        ),
        pytest.param(
            "cancelled",
            "partial\n\nerror: cancelled",
            f"{TOOL_MARKER} Agent stopped  Scan the tests  12 tools · 45s · $0.03\n  partial\n  error: cancelled\n",
            id="stopped",
        ),
        pytest.param(
            "failed",
            "error: provider down",
            f"{TOOL_MARKER} Agent failed  Scan the tests  12 tools · 45s · $0.03\n  error: provider down\n",
            id="failed",
        ),
    ],
)
def test_agent_job_lines(status: str, reply: str, expected: str) -> None:
    assert _plain(job_lines(_agent_job_block(reply, status=status), 80)) == expected


def test_agent_transcript_prints_every_turn_between_rules() -> None:
    messages: list[ConversationMessage] = [
        {"role": "user", "content": [{"type": "text", "text": f"question {index}"}]} for index in range(4)
    ]
    messages.append({"role": "assistant", "content": [{"type": "text", "text": "the answer"}]})

    rendered = _plain(agent_transcript("Find the config loader", messages, width=80))

    assert rendered.startswith("── Agent: Find the config loader ──\n\n❯ question 0\n")
    assert rendered.endswith("❯ question 3\nthe answer\n\n── end ──\n")


def test_history_shows_a_python_call_with_its_recorded_calls() -> None:
    records = [
        {"name": "read", "input": {"path": f"a{index}.py"}, "output": "x", "is_error": False, "metadata": None}
        for index in range(6)
    ]
    records.append(
        {
            "name": "mcp__github__create_issue",
            "input": {"title": "Bug"},
            "output": "error: nope",
            "is_error": True,
            "metadata": None,
        }
    )
    messages: list[ConversationMessage] = [
        {"role": "user", "content": [{"type": "text", "text": "count them"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "p1", "name": "python", "input": {"description": "Count", "code": "..."}},
                {"type": "tool_use", "id": "p2", "name": "python", "input": {"description": "Add", "code": "1"}},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "p1",
                    "output": "7",
                    "is_error": False,
                    "metadata": {"calls": records, "omitted": 2},
                },
                {"type": "tool_result", "tool_use_id": "p2", "output": "1", "is_error": False},
            ],
        },
    ]

    renderables = history_preview(messages, width=80)
    assert _plain(renderables).endswith(
        f"{TOOL_MARKER} Python  Count\n"
        "  … +2 calls\n"
        + "".join(f"  ├ Read  a{index}.py\n" for index in range(2, 6))
        + "  └ github: create_issue  title=Bug\n"
        "  … +2 calls not recorded\n"
        f"{TOOL_MARKER} Python  Add\n"
    )
    # Color is the only failure indicator on a nested call row in history.
    failed = next(r for r in renderables if isinstance(r, Text) and "create_issue" in r.plain)
    assert [span.style for span in failed.spans[:2]] == [MUTED, ERROR]


def test_history_preview_shows_background_results_as_tool_cards() -> None:
    job = _job_block("line a")
    messages: list[ConversationMessage] = [
        {"role": "user", "content": [{"type": "text", "text": "run the tests"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "started"}]},
        {"role": "user", "content": [job]},
        {"role": "assistant", "content": [{"type": "text", "text": "tests failed"}]},
        {"role": "user", "content": [job, {"type": "text", "text": "fix it"}], "meta": {"steer": True}},
    ]

    rendered = _plain(history_preview(messages, width=80))

    # The wake message is only the card; the steered one is the card, then the user's text.
    assert f"started\n\n{_job_card(1)}\n  line a\ntests failed\n\n" in rendered
    assert rendered.endswith(f"tests failed\n\n{_job_card(1)}\n  line a\n❯ fix it\n")
    assert rendered.count("❯") == 2
