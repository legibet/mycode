"""Tests for the CLI's python tool, which runs code that calls tools as functions."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from mycode import (
    Agent,
    Event,
    Hooks,
    ToolContext,
    ToolDoneEvent,
    ToolExecutionResult,
    ToolHookContext,
    ToolSpec,
    ToolStartEvent,
    build_message,
    tool,
)
from mycode.messages import image_block, text_block, tool_use_block
from mycode.providers.base import MessageDone
from mycode_cli.codemode import ToolModule, python_tools
from mycode_cli.config import WebConfig
from mycode_cli.workspace import CliDeps


class _Provider:
    """Answers with one tool call per given ``(name, input)``, then with text."""

    def __init__(self, *calls: tuple[str, dict[str, Any]]) -> None:
        self._calls = list(calls)
        self._count = 0

    async def stream_turn(self, request):
        if not self._calls:
            yield MessageDone(build_message("assistant", [text_block("done")], meta={"stop_reason": "stop"}))
            return
        name, tool_input = self._calls.pop(0)
        self._count += 1
        block = tool_use_block(tool_id=f"call_{self._count}", name=name, input=tool_input)
        yield MessageDone(build_message("assistant", [block], meta={"stop_reason": "tool_use"}))


def _notes(tools: Sequence[ToolSpec] | Mapping[str, ToolSpec]) -> ToolModule:
    """The module ``notes`` the test code imports: each tool as a function of its own name, or of its key."""

    functions = tools if isinstance(tools, Mapping) else {spec.name: spec for spec in tools}
    return ToolModule("notes", "Notes to load and save", functions)


def _python_tool(tools: Sequence[ToolSpec] | Mapping[str, ToolSpec]) -> ToolSpec:
    return python_tools([_notes(tools)])[0]


def _deps(cwd: Path) -> CliDeps:
    return CliDeps(cwd=cwd, tool_output_dir=cwd, web=WebConfig())


def _agent(tmp_path: Path, tools: list[ToolSpec], **options: Any) -> Agent:
    """An agent whose one tool is the python tool, with ``tools`` in the module its code imports."""

    return Agent(
        model="gpt-5.5",
        session_dir=tmp_path,
        session_id="session",
        tools=[_python_tool(tools)],
        deps=_deps(tmp_path),
        **options,
    )


async def _chat(agent: Agent, *calls: tuple[str, dict[str, Any]]) -> list[Event]:
    with patch("mycode.agent.get_provider_adapter", return_value=_Provider(*calls)):
        return [event async for event in agent.achat("go") if event.type != "usage"]


def _python(code: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    return "python", {"description": "test", "code": code, **extra}


def _done(events: list[Event], tool_use_id: str = "call_1") -> ToolDoneEvent:
    return next(event for event in events if isinstance(event, ToolDoneEvent) and event.tool_use_id == tool_use_id)


async def _search(modules: Sequence[ToolModule], **args: Any) -> str:
    search = python_tools(modules)[1]
    return (await search.execute(ToolContext(deps=None), args)).output


async def _signature(spec: ToolSpec) -> str:
    """What search_tools shows of ``spec`` when it is the one function of its module."""

    return await _search([_notes([spec])], query="", module="notes")


@tool(parallel_safe=True)
def load(name: str) -> str:
    """Load a note.

    Args:
        name: Which note.
    """

    if name == "missing":
        return ToolExecutionResult(output="error: no such note", is_error=True)  # ty: ignore[invalid-explicit-return]
    return f"note {name}"


@tool
def save(name: str, text: str) -> str:
    """Save a note."""

    return f"saved {name}"


# ---------------------------------------------------------------------------
# Modules and function signatures
# ---------------------------------------------------------------------------


def test_python_description_lists_modules_without_function_signatures() -> None:
    archive = ToolModule("notes_archive", "Old  notes,\nby year", {"find": load})

    python, search = python_tools([_notes([save]), archive])

    assert "- `notes`: Notes to load and save\n- `notes_archive`: Old notes, by year\n" in python.description
    assert "def find(" not in python.description
    assert "def save(" not in python.description
    assert search.name == "search_tools"


async def test_search_lists_a_small_module_with_its_signatures_and_docstrings() -> None:
    listing = await _search([_notes([load, save])], query="", module="notes")

    assert listing == (
        "# from notes import load\n"
        "async def load(name: str) -> str:\n"
        '    """Load a note.\n\n    Args:\n        name: Which note.\n    """\n'
        "\n"
        "# from notes import save\n"
        "async def save(name: str, text: str) -> str:\n"
        '    """Save a note."""\n'
    )


async def test_signatures_follow_the_json_schema() -> None:
    spec = ToolSpec(
        name="create_issue",
        description="Create an issue.",
        input_schema={
            "type": "object",
            "properties": {
                "state": {"enum": ["open", "closed"], "default": "open"},
                "title": {"type": "string"},
                "labels": {"type": "array", "items": {"$ref": "#/$defs/Label"}},
                "class": {"type": ["string", "null"]},
                "x-id": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
                "extra": {"type": "object", "additionalProperties": True},
            },
            "required": ["title"],
            "$defs": {
                "Label": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Label\nname"},
                        "parent": {"$ref": "#/$defs/Label"},
                    },
                    "required": ["name"],
                }
            },
        },
        output_schema={"type": "object", "properties": {"number": {"type": "integer"}}, "required": ["number"]},
        runner=lambda ctx, args: ToolExecutionResult(output=""),
    )

    assert (
        "class CreateIssueLabel(TypedDict):\n"
        "    # Label name\n"
        "    name: str\n"
        "    parent: NotRequired[Any]\n"
        "\n"
        "class CreateIssueResult(TypedDict):\n"
        "    number: int\n"
        "\n"
        "async def create_issue(\n"
        "    title: str,\n"
        '    state: Literal["open", "closed"] = "open",\n'
        "    labels: list[CreateIssueLabel] | None = None,\n"
        "    class_: str | None = None,\n"
        "    x_id: int | str | None = None,\n"
        "    extra: dict[str, Any] | None = None,\n"
        ") -> CreateIssueResult:\n"
        '    """Create an issue."""\n'
    ) in await _signature(spec)


def _spec(name: str, input_schema: dict[str, Any]) -> ToolSpec:
    def echo(ctx: ToolContext[Any], args: dict[str, Any]) -> ToolExecutionResult:
        return ToolExecutionResult(output=repr(args))

    return ToolSpec(name=name, description="Echo the input.", input_schema=input_schema, runner=echo)


_QUERY = _spec(
    "query",
    {
        "$ref": "#/$defs/Query",
        "$defs": {
            "Query": {
                "type": "object",
                "properties": {
                    "table": {"type": "string"},
                    "color": {"enum": [None, "red"]},
                    "options": {
                        "type": "object",
                        "properties": {"limit": {"type": "integer"}},
                        "additionalProperties": True,
                    },
                },
                "required": ["table"],
                "additionalProperties": {"type": "integer"},
            }
        },
    },
)


async def test_signatures_cover_a_referenced_root_and_open_objects() -> None:
    assert (
        "async def query(\n"
        "    table: str,\n"
        '    color: Literal["red"] | None = None,\n'
        "    options: dict[str, Any] | None = None,\n"
        "    **kwargs: int,\n"
        ") -> str:\n"
    ) in await _signature(_QUERY)
    record = _spec("record", {"type": "object", "properties": {}, "additionalProperties": {}})
    assert "async def record(**kwargs: Any) -> str:" in await _signature(record)


async def test_a_call_sends_extra_keywords_and_an_allowed_null() -> None:
    result = await _run([_QUERY], 'from notes import query\nawait query("notes", color=None, options=None, page=2)')

    assert result.output == "{'table': 'notes', 'color': None, 'page': 2}"


def test_module_and_function_names_must_be_python_names() -> None:
    with pytest.raises(ValueError, match="not a Python identifier"):
        python_tools([ToolModule("bad-name", "x", {"find": load})])
    with pytest.raises(ValueError, match="not a Python identifier"):
        _python_tool({"find-note": load})
    with pytest.raises(ValueError, match="distinct names"):
        python_tools([ToolModule("archive", "x", {"find": load}), ToolModule("archive", "y", {"keep": save})])


@pytest.mark.parametrize("name", ["load", "python", "search_tools", "read", "write"])
def test_tool_names_must_be_distinct_also_from_the_tools_of_the_code(name: str) -> None:
    # Hooks and UIs tell nested calls apart by tool name, and the code's file reads and writes are `read` and `write`.
    with pytest.raises(ValueError, match="duplicate tool name"):
        _python_tool({"find": load, "keep": replace(save, name=name)})


# ---------------------------------------------------------------------------
# Running code
# ---------------------------------------------------------------------------


async def _run(
    tools: Sequence[ToolSpec] | Mapping[str, ToolSpec], code: str, *, cwd: Path | None = None
) -> ToolExecutionResult:
    """Run the python tool by hand: nested calls run directly, without an agent."""

    ctx = ToolContext(deps=_deps(cwd or Path.cwd()), supports_image_input=True)
    return await _python_tool(tools).execute(ctx, {"description": "test", "code": code})


async def test_code_calls_tools_and_returns_prints_and_the_last_expression(tmp_path: Path) -> None:
    code = (
        "from notes import load, save\n"
        'a, b = await asyncio.gather(load("a"), load(name="b"))\n'
        "print(a)\n"
        'await save("c", "hi")\n'
        "[a, b]"
    )
    agent = _agent(tmp_path, [load, save])

    events = await _chat(agent, _python(code))

    nested = [event for event in events if getattr(event, "parent_tool_use_id", None) == "call_1"]
    assert [event.tool_call["name"] for event in nested if isinstance(event, ToolStartEvent)] == [
        "load",
        "load",
        "save",
    ]
    done = _done(events)
    assert not done.is_error
    assert done.output == 'note a\n["note a", "note b"]'
    assert done.metadata == {
        "calls": [
            {"name": "load", "input": {"name": "a"}, "output": "note a", "is_error": False, "metadata": None},
            {"name": "load", "input": {"name": "b"}, "output": "note b", "is_error": False, "metadata": None},
            {
                "name": "save",
                "input": {"name": "c", "text": "hi"},
                "output": "saved c",
                "is_error": False,
                "metadata": None,
            },
        ],
        "omitted": 0,
        "printed": 27,
        "error": None,
    }


async def test_a_function_is_imported_by_its_name_in_the_module_and_called_as_its_tool() -> None:
    result = await _run({"find": load}, 'from notes import find\nawait find("a")')

    assert result.output == "note a"
    assert result.metadata is not None
    assert result.metadata["calls"][0]["name"] == "load"


async def test_code_that_fails_the_check_does_not_run() -> None:
    result = await _run([load, save], 'from notes import load, save\nawait save("a", "text")\nawait load(1)')

    assert result.is_error
    assert result.output.startswith("The code did not pass the check and nothing was executed.\n\nmain.py:3:")
    assert result.metadata is not None
    assert result.metadata["calls"] == []
    assert result.metadata["error"].startswith("main.py:3:")


_PATCH = replace(
    _spec(
        "patch",
        {
            "type": "object",
            "properties": {
                "changes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"old": {"type": "string"}, "new": {"type": "string"}},
                        "required": ["old", "new"],
                    },
                },
                "mode": {"enum": ["fast", "safe"]},
            },
            "required": ["changes"],
        },
    ),
    output_schema={"type": "object", "properties": {"applied": {"type": "integer"}}, "required": ["applied"]},
)


async def test_the_check_takes_arguments_that_went_through_variables() -> None:
    # The checker infers list[dict[str, str]] here, which is not the list of TypedDicts shown.
    code = (
        "from notes import patch\n"
        'changes = [{"old": old, "new": new} for old, new in [("a", "b")]]\n'
        'for mode in ["safe"]:\n'
        "    await patch(changes, mode=mode)\n"
    )

    result = await _run([_PATCH], code)

    assert "changes: list[PatchChanges]" in await _signature(_PATCH)
    assert result.metadata is not None
    assert result.metadata["calls"][0]["input"] == {"changes": [{"old": "a", "new": "b"}], "mode": "safe"}


@pytest.mark.parametrize(
    "call",
    ['await patch("ab")', 'await patch([], mode="quick")', 'await patch([], style="safe")', "await patch()"],
)
async def test_the_check_still_refuses_a_call_the_signature_cannot_take(call: str) -> None:
    result = await _run([_PATCH], f"from notes import patch\n{call}")

    assert result.is_error is True
    assert result.output.startswith("The code did not pass the check and nothing was executed.")


async def test_the_check_holds_a_result_to_its_exact_type() -> None:
    result = await _run([_PATCH], 'from notes import patch\n(await patch([]))["count"]')

    assert result.is_error is True
    assert result.output.startswith("The code did not pass the check and nothing was executed.")
    assert '"count"' in result.output


async def test_a_failed_call_raises_and_an_uncaught_failure_lists_the_calls_made() -> None:
    code = (
        "from notes import load, save\n"
        "try:\n"
        '    await load("missing")\n'
        "except RuntimeError as exc:\n"
        '    print("caught:", exc)\n'
        'await load("a")\n'
        'await load("b")\n'
        'await save("c", "text " * 100)\n'
        'await load("missing")\n'
    )

    result = await _run([load, save], code)

    assert result.is_error
    printed, traceback, calls = result.output.split("\n\n")
    assert printed == "caught: error: no such note"
    assert traceback.startswith("Traceback (most recent call last):")
    assert traceback.endswith("RuntimeError: error: no such note")
    assert calls.splitlines() == [
        "Calls made before the failure (not undone):",
        '  1. load(name="missing") -> failed: error: no such note',
        "  2-3. load (2 calls)",
        '  4. save(name="c", text="text text text text text text text text text text text tex…)',
        '  5. load(name="missing") -> failed: error: no such note',
    ]


async def test_a_failure_is_named_by_the_first_line_of_its_error() -> None:
    @tool
    def goto(url: str) -> ToolExecutionResult:
        """Open a page."""
        return ToolExecutionResult(output="tab: 7\n\nTimeoutError: no element\n\nPage: 1 navigation", is_error=True)

    result = await _run([goto], 'from notes import goto\nawait goto("u")')

    assert result.metadata is not None
    assert result.metadata["error"] == "RuntimeError: tab: 7"
    # The model still gets the whole error.
    assert "TimeoutError: no element\n\nPage: 1 navigation" in result.output


async def test_search_finds_functions_and_lists_modules() -> None:
    module = _notes({"find": load, "store": save})

    assert await _search([module], query="") == "notes: Notes to load and save (2 functions)"
    signatures = await _search([module], query="save")
    assert signatures.startswith("# from notes import store\nasync def store(name: str, text: str) -> str:")
    assert "async def find" not in signatures
    assert await _search([module], query="", module="other") == "No module named 'other'. Modules: notes"


async def test_search_ranks_functions_by_the_words_of_the_query() -> None:
    def module(name: str, functions: dict[str, str]) -> ToolModule:
        specs = {
            function: replace(load, name=f"{name}_{function}", description=description)
            for function, description in functions.items()
        }
        return ToolModule(name, "", specs)

    browser = module("mcp_browser", {"handoff": "Hand a tab to the user.", "screenshot": "Capture the tab."})
    github = module("mcp_github", {"listIssues": "List what is open.", "get_commit": "Get a commit."})
    linear = module("mcp_linear", {"list_issues": "List the tickets."})

    async def found(query: str) -> list[str]:
        output = await _search([browser, github, linear], query=query)
        return [line.removeprefix("# from ") for line in output.split("\n") if line.startswith("# from ")]

    # Whole words count, not letters inside one: "a" and "of" are in "handoff".
    assert (await found("take a screenshot of the page"))[0] == "mcp_browser import screenshot"
    # A name is searched by the words it is made of, and a word by its start.
    assert await found("issue") == ["mcp_github import listIssues", "mcp_linear import list_issues"]
    assert await found("iss") == []
    # A word of the module's name tells its functions from those of another module.
    assert (await found("linear issues"))[0] == "mcp_linear import list_issues"
    assert (await found("github issues"))[0] == "mcp_github import listIssues"


async def test_the_listing_of_a_large_module_is_bounded() -> None:
    functions = {
        f"find_{index}": replace(load, name=f"load_{index}", description="Load a note. " * 100) for index in range(130)
    }

    listing = (await _search([_notes(functions)], query="", module="notes")).split("\n")

    assert len(listing) == 101
    assert listing[0].startswith("find_0: Load a note.")
    assert max(map(len, listing)) <= 120
    assert listing[-1] == "30 more functions not listed; search the module with words."


async def test_a_call_that_was_not_awaited_is_cancelled_and_reported() -> None:
    cancelled = asyncio.Event()

    @tool
    async def slow(name: str) -> str:
        """Take a long time."""
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return name

    async with asyncio.timeout(5):
        result = await _run([slow], 'from notes import slow\npending = slow("a")\n"finished"')

    assert cancelled.is_set()
    assert not result.is_error
    assert result.output == (
        'finished\n\nCalls cancelled because the code did not await them:\n  1. slow(name="a") -> cancelled'
    )


async def test_long_output_keeps_its_start_and_end_and_is_saved_whole(tmp_path: Path) -> None:
    result = await _run([], 'print("a" * 30000)\nprint("b" * 30000)\n"c" * 30000', cwd=tmp_path)
    [saved] = tmp_path.glob("python-*.txt")

    assert len(result.output) < 51_000
    assert result.output.startswith("aaaa")
    assert result.output.endswith("cccc")
    assert f"characters of output omitted. Full output: {saved} ...]" in result.output
    assert saved.read_text(encoding="utf-8") == f"{'a' * 30000}\n{'b' * 30000}\n{'c' * 30000}"


async def test_images_returned_by_calls_are_attached_after_the_text() -> None:
    image = image_block(data="aGk=", mime_type="image/png")

    @tool
    def view(name: str) -> ToolExecutionResult:
        """Look at an image."""
        return ToolExecutionResult(output=f"image {name}", content=[text_block(f"image {name}"), image])

    result = await _run([view], 'from notes import view\nawait view("a")')

    assert result.content == [text_block("image a"), image]


async def test_denying_a_nested_call_stops_the_run_and_keeps_the_refusal(tmp_path: Path) -> None:
    hooks = Hooks()
    agent = _agent(tmp_path, [load, save], hooks=hooks)
    seen_parents: list[ToolHookContext[Any] | None] = []

    @hooks.before_tool
    async def review(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
        if ctx.tool_name != "save":
            return None
        seen_parents.append(ctx.parent)
        # What a user's Deny does: stop the run, then refuse the call.
        agent.cancel()
        return ToolExecutionResult(output="error: permission denied by user", is_error=True)

    code = 'from notes import load, save\nprint(await load("a"))\nawait save("b", "text")\nprint("not reached")'
    events = await _chat(agent, _python(code))

    [parent] = seen_parents
    assert parent is not None
    assert parent.tool_input["description"] == "test"
    assert events[-1].type == "cancelled"
    assert _done(events, "call_1/2").output == "error: permission denied by user"
    done = _done(events)
    assert done.is_error
    assert done.output == (
        "note a\n\n"
        "error: cancelled\n\n"
        "Calls made before the cancellation (not undone):\n"
        '  1. load(name="a")\n'
        '  2. save(name="b", text="text") -> failed: error: permission denied by user'
    )


async def test_cancelling_the_run_ends_the_code_and_its_calls(tmp_path: Path) -> None:
    started = asyncio.Event()

    @tool
    async def wait_forever() -> str:
        """Never returns."""
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    agent = _agent(tmp_path, [wait_forever])

    async def stop() -> None:
        await started.wait()
        agent.cancel()

    stopper = asyncio.create_task(stop())
    async with asyncio.timeout(10):
        events = await _chat(agent, _python('from notes import wait_forever\nprint("before")\nawait wait_forever()'))
    await stopper

    assert events[-1].type == "cancelled"
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == (
        "before\n\nerror: cancelled\n\nCalls made before the cancellation (not undone):\n  1. wait_forever() -> cancelled"
    )


async def test_giving_up_a_nested_python_call_ends_the_calls_of_its_code(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    @tool
    async def wait_forever() -> str:
        """Never returns."""
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "unreachable"

    python = _python_tool([wait_forever])

    @tool
    async def impatient(ctx: ToolContext[None]) -> str:
        """Run code and give it up."""
        code = "from notes import wait_forever\nawait wait_forever()"
        run = ctx.start_call(python, {"description": "wait", "code": code})
        await started.wait()
        run.cancel()
        await asyncio.wait([run])
        return "gave up" if run.cancelled() else "finished"

    agent = Agent(model="gpt-5.5", session_dir=tmp_path, session_id="session", tools=[impatient], deps=_deps(tmp_path))
    async with asyncio.timeout(5):
        events = await _chat(agent, ("impatient", {}))

    assert cancelled.is_set()
    assert events[-1].type != "cancelled"
    assert _done(events, "call_1/1/1").output == "error: cancelled"
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == "gave up"


async def test_a_call_that_finished_keeps_its_result_when_the_code_ends_first(tmp_path: Path) -> None:
    mark_started = asyncio.Event()
    allow_mark = asyncio.Event()
    mark_finished = asyncio.Event()
    python_finished = asyncio.Event()
    hooks = Hooks()

    @tool(parallel_safe=True)
    async def mark() -> str:
        """Leave a mark."""
        mark_started.set()
        await allow_mark.wait()
        return "applied"

    @tool(parallel_safe=True)
    async def go() -> str:
        """Continue once mark is running."""
        await mark_started.wait()
        return "ok"

    @hooks.after_tool
    def track(ctx: ToolHookContext[Any], _result: ToolExecutionResult) -> None:
        if ctx.tool_name == "mark":
            mark_finished.set()
        elif ctx.tool_name == "python":
            python_finished.set()

    agent = _agent(tmp_path, [mark, go], hooks=hooks)
    code = 'from notes import go, mark\npending = mark()\nawait go()\n"finished"'
    events: list[Event] = []
    async with asyncio.timeout(5):
        with patch("mycode.agent.get_provider_adapter", return_value=_Provider(_python(code))):
            async for event in agent.achat("go"):
                events.append(event)
                if isinstance(event, ToolDoneEvent) and event.tool_use_id == "call_1/2":
                    # Hold go()'s delivery so the code stays suspended while mark() finishes and queues its end.
                    allow_mark.set()
                    await mark_finished.wait()
                    for _ in range(3):
                        await asyncio.sleep(0)
                elif isinstance(event, ToolDoneEvent) and event.tool_use_id == "call_1/1":
                    # mark() queued its end before the code finished, then the code ends while delivery is pending.
                    assert not python_finished.is_set()
                    await python_finished.wait()

    assert _done(events, "call_1/1").output == "applied"
    done = _done(events)
    assert done.output == "finished"
    assert done.metadata == {
        "calls": [
            {"name": "mark", "input": {}, "output": "applied", "is_error": False, "metadata": None},
            {"name": "go", "input": {}, "output": "ok", "is_error": False, "metadata": None},
        ],
        "omitted": 0,
        "printed": 8,
        "error": None,
    }


async def test_stopping_the_run_while_failed_code_winds_down_keeps_its_report(tmp_path: Path) -> None:
    running = asyncio.Event()
    cleaning = asyncio.Event()
    release = asyncio.Event()

    @tool(parallel_safe=True)
    async def slow_to_stop() -> str:
        """Take a while to stop."""
        running.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleaning.set()
            await release.wait()
            raise
        return "unreachable"

    @tool(parallel_safe=True)
    async def started() -> str:
        """Return once the slow call runs."""
        await running.wait()
        return "started"

    agent = _agent(tmp_path, [slow_to_stop, started])

    async def stop() -> None:
        await cleaning.wait()
        agent.cancel()
        await asyncio.sleep(0)
        release.set()

    stopper = asyncio.create_task(stop())
    code = (
        "from notes import slow_to_stop, started\n"
        "pending = slow_to_stop()\n"
        "print(await started())\n"
        'raise ValueError("broken")'
    )
    async with asyncio.timeout(5):
        events = await _chat(agent, _python(code))
    await stopper

    assert events[-1].type == "cancelled"
    done = _done(events)
    assert done.is_error
    assert done.output == (
        "started\n\n"
        "error: cancelled\n\n"
        "Calls made before the cancellation (not undone):\n"
        "  1. slow_to_stop() -> cancelled\n"
        "  2. started()"
    )


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


async def test_code_reads_and_writes_files_in_the_working_directory(tmp_path: Path) -> None:
    (tmp_path / "in.txt").write_text("hello", encoding="utf-8")

    result = await _run([], 'Path("out/copy.txt").write_text(Path("in.txt").read_text().upper())', cwd=tmp_path)

    assert result.output == "5"
    assert (tmp_path / "out" / "copy.txt").read_text(encoding="utf-8") == "HELLO"
    assert result.metadata is not None
    # Each read and write is a nested call to a tool the hooks know, with the path as the model wrote it.
    assert [(call["name"], call["input"]) for call in result.metadata["calls"]] == [
        ("read", {"path": "in.txt"}),
        ("write", {"path": "out/copy.txt", "content": "HELLO"}),
    ]


async def test_reading_a_missing_file_raises_an_os_error(tmp_path: Path) -> None:
    code = 'try:\n    Path("missing.txt").read_text()\nexcept OSError as exc:\n    print("caught:", exc)'

    result = await _run([], code, cwd=tmp_path)

    assert not result.is_error
    assert result.output.startswith("caught: error: failed to read file:")


# A glob that found nothing would read as a directory without files.
@pytest.mark.parametrize(("code", "name"), [('open("in.txt")', "open"), ('list(Path(".").glob("*.txt"))', "Path.scan")])
async def test_other_file_operations_name_the_ones_there_are(tmp_path: Path, code: str, name: str) -> None:
    (tmp_path / "in.txt").write_text("hello", encoding="utf-8")

    result = await _run([], code, cwd=tmp_path)

    assert result.is_error
    assert f"NotImplementedError: {name} is not available" in result.output
    assert "Path(path).read_text()" in result.output
    assert result.metadata is not None
    assert result.metadata["calls"] == []


async def test_a_write_refused_by_a_hook_raises_and_writes_nothing(tmp_path: Path) -> None:
    hooks = Hooks()

    @hooks.before_tool
    async def review(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
        if ctx.tool_name == "write":
            return ToolExecutionResult(output="error: permission denied", is_error=True)
        return None

    code = 'try:\n    Path("out.txt").write_text("text")\nexcept OSError as exc:\n    print("refused:", exc)'
    events = await _chat(_agent(tmp_path, [], hooks=hooks), _python(code))

    assert _done(events).output == "refused: error: permission denied"
    assert not (tmp_path / "out.txt").exists()
