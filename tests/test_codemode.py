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


def _python_tool(
    tools: Sequence[ToolSpec], modules: Sequence[ToolModule] = (), *, stubs: Mapping[str, str] | None = None
) -> ToolSpec:
    return python_tools(tools, modules, stubs=stubs)[0]


def _agent(tmp_path: Path, functions: list[ToolSpec], **options: Any) -> Agent:
    """An agent whose one tool is the python tool, with ``functions`` callable from its code."""

    return Agent(
        model="gpt-5.5", session_dir=tmp_path, session_id="session", tools=[_python_tool(functions)], **options
    )


async def _chat(agent: Agent, *calls: tuple[str, dict[str, Any]]) -> list[Event]:
    with patch("mycode.agent.get_provider_adapter", return_value=_Provider(*calls)):
        return [event async for event in agent.achat("go") if event.type != "usage"]


def _python(code: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    return "python", {"description": "test", "code": code, **extra}


def _done(events: list[Event], tool_use_id: str = "call_1") -> ToolDoneEvent:
    return next(event for event in events if isinstance(event, ToolDoneEvent) and event.tool_use_id == tool_use_id)


@tool(parallel_safe=True)
def load(name: str) -> str:
    """Load a note.

    Args:
        name: Which note.
    """

    if name == "missing":
        return ToolExecutionResult(output="error: no such note", is_error=True)  # ty: ignore[invalid-return-type]
    return f"note {name}"


@tool
def save(name: str, text: str) -> str:
    """Save a note."""

    return f"saved {name}"


# ---------------------------------------------------------------------------
# Function signatures
# ---------------------------------------------------------------------------


def test_description_lists_global_functions_and_names_modules() -> None:
    module = ToolModule("notes_archive", "Old  notes,\nby year", {"find": replace(load, name="find_old_note")})

    description = _python_tool([load, save], [module]).description

    assert (
        'async def load(name: str) -> str:\n    """Load a note.\n\n    Args:\n        name: Which note.\n    """\n'
    ) in description
    assert 'async def save(name: str, text: str) -> str:\n    """Save a note."""\n' in description
    assert "- `notes_archive`: Old notes, by year\n" in description
    assert "def find(" not in description
    # The signatures of a module's functions come from search_tools, a tool there is only with modules.
    assert [spec.name for spec in python_tools([load, save], [module])] == ["python", "search_tools"]
    assert [spec.name for spec in python_tools([load, save])] == ["python"]
    assert "search_tools" not in _python_tool([load]).description


def test_signatures_follow_the_json_schema() -> None:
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

    description = _python_tool([spec]).description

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
    ) in description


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


def test_an_empty_schema_for_additional_properties_takes_any() -> None:
    record = _spec("record", {"type": "object", "properties": {}, "additionalProperties": {}})

    assert "async def record(**kwargs: Any) -> str:" in _python_tool([record]).description


def test_signatures_cover_a_referenced_root_and_open_objects() -> None:
    assert (
        "async def query(\n"
        "    table: str,\n"
        '    color: Literal["red"] | None = None,\n'
        "    options: dict[str, Any] | None = None,\n"
        "    **kwargs: int,\n"
        ") -> str:\n"
    ) in _python_tool([_QUERY]).description


async def test_a_call_sends_extra_keywords_and_an_allowed_null() -> None:
    result = await _run([_QUERY], 'await query("notes", color=None, options=None, page=2)')

    assert result.output == "{'table': 'notes', 'color': None, 'page': 2}"


_FETCH_STUB = """\
class Page(TypedDict):
    status: int

@overload
async def fetch(url: str, *, raw: Literal[False] = False) -> Page: ...
@overload
async def fetch(url: str, *, raw: Literal[True]) -> str: ...
"""


@tool
def fetch(url: str, raw: bool = False) -> ToolExecutionResult:
    """Fetch a page.

    Args:
        url: Where from.
    """

    return ToolExecutionResult(output="<html>", value=None if raw else {"status": 200})


def test_a_stub_replaces_the_signature_and_keeps_the_tool_docstring() -> None:
    description = _python_tool([fetch], stubs={"fetch": _FETCH_STUB}).description

    assert (
        "@overload\n"
        "async def fetch(url: str, *, raw: Literal[False] = False) -> Page: ...\n"
        "@overload\n"
        "async def fetch(url: str, *, raw: Literal[True]) -> str:\n"
        '    """Fetch a page.\n'
        "\n"
        "    Args:\n"
        "        url: Where from.\n"
        '    """\n'
    ) in description


@pytest.mark.parametrize(
    "stub",
    [
        "async def other(url: str, raw: bool = False) -> str: ...",
        "async def fetch(url: str) -> str: ...",
        "async def fetch(url: str, raw: bool, more: int) -> str: ...",
        "def fetch(url: str, raw: bool = False) -> str: ...",
        "class Fetcher:\n    async def fetch(self, url: str, raw: bool = False) -> str: ...",
        "async def fetch(url: str, /, raw: bool = False) -> str: ...",
        "@overload\nasync def fetch(url: str, *, raw: bool) -> str: ...\n"
        "@overload\nasync def fetch(raw: bool, *, url: str) -> str: ...",
    ],
)
def test_a_stub_must_declare_the_tool_and_its_parameters(stub: str) -> None:
    with pytest.raises(ValueError, match="stub of 'fetch'"):
        _python_tool([fetch], stubs={"fetch": stub})


def test_script_tool_names_must_be_python_names() -> None:
    with pytest.raises(ValueError, match="not a Python identifier"):
        _python_tool([], [ToolModule("bad-name", "x", {"find": load})])
    with pytest.raises(ValueError, match="distinct names"):
        _python_tool([load], [ToolModule("load", "x", {"find": save})])
    with pytest.raises(ValueError, match="distinct names"):
        _python_tool([], [ToolModule("archive", "x", {"find": load}), ToolModule("archive", "y", {"keep": save})])


def test_tool_names_must_be_distinct_across_functions_and_modules() -> None:
    with pytest.raises(ValueError, match="duplicate tool name"):
        _python_tool([load], [ToolModule("archive", "x", {"find": load})])
    with pytest.raises(ValueError, match="duplicate tool name"):
        _python_tool([replace(load, name="python")])


# ---------------------------------------------------------------------------
# Running code
# ---------------------------------------------------------------------------


async def _run(
    tools: list[ToolSpec],
    code: str,
    modules: Sequence[ToolModule] = (),
    *,
    stubs: Mapping[str, str] | None = None,
    output_dir: Path = Path("unused"),
) -> ToolExecutionResult:
    """Run the python tool by hand: nested calls run directly, without an agent."""

    spec = _python_tool(tools, modules, stubs=stubs)
    deps = CliDeps(cwd=Path.cwd(), tool_output_dir=output_dir, web=WebConfig())
    ctx = ToolContext(deps=deps, supports_image_input=True)
    return await spec.execute(ctx, {"description": "test", "code": code})


async def test_functions_of_the_python_tool_are_unknown_to_the_model(tmp_path: Path) -> None:
    events = await _chat(_agent(tmp_path, [load]), ("load", {"name": "a"}))

    done = _done(events)
    assert done.is_error
    assert done.output == "error: unknown tool: load"


async def test_code_calls_tools_and_returns_prints_and_the_last_expression(tmp_path: Path) -> None:
    code = (
        "import asyncio\n"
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
    assert next(event for event in nested if isinstance(event, ToolStartEvent) and event.tool_call["name"] == "save")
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


async def test_asyncio_needs_no_import() -> None:
    result = await _run([load], 'await asyncio.gather(load("a"), load("b"))')

    assert result.output == '["note a", "note b"]'


async def test_code_that_fails_the_check_does_not_run() -> None:
    result = await _run([load, save], 'await save("a", "text")\nawait load(1)')

    assert result.is_error
    assert result.output.startswith("The code did not pass the check and nothing was executed.\n\nmain.py:2:")
    assert result.metadata is not None
    assert result.metadata["calls"] == []
    assert result.metadata["error"].startswith("main.py:2:")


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
        'changes = [{"old": old, "new": new} for old, new in [("a", "b")]]\n'
        'for mode in ["safe"]:\n'
        "    await patch(changes, mode=mode)\n"
    )

    result = await _run([_PATCH], code)

    assert "changes: list[PatchChanges]" in _python_tool([_PATCH]).description
    assert result.metadata is not None
    assert result.metadata["calls"][0]["input"] == {"changes": [{"old": "a", "new": "b"}], "mode": "safe"}


@pytest.mark.parametrize(
    "code",
    ['await patch("ab")', 'await patch([], mode="quick")', 'await patch([], style="safe")', "await patch()"],
)
async def test_the_check_still_refuses_a_call_the_signature_cannot_take(code: str) -> None:
    result = await _run([_PATCH], code)

    assert result.output.startswith("The code did not pass the check and nothing was executed.")


async def test_the_check_holds_a_result_to_its_exact_type() -> None:
    result = await _run([_PATCH], '(await patch([]))["count"]')

    assert result.output.startswith("The code did not pass the check and nothing was executed.")
    assert '"count"' in result.output


async def test_a_failed_call_raises_and_an_uncaught_failure_lists_the_calls_made() -> None:
    code = (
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

    result = await _run([goto], 'await goto("u")')

    assert result.metadata is not None
    assert result.metadata["error"] == "RuntimeError: tab: 7"
    # The model still gets the whole error.
    assert "TimeoutError: no element\n\nPage: 1 navigation" in result.output


async def test_a_call_with_a_value_returns_it_also_when_it_failed() -> None:
    @tool
    def check(ok: bool) -> ToolExecutionResult:
        """Report a status."""
        return ToolExecutionResult(output="text for the model", value={"ok": ok}, is_error=not ok)

    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    code = '[(await check(False))["ok"], (await fetch("u"))["status"], await fetch("u", raw=True)]'

    result = await _run([replace(check, output_schema=schema), fetch], code, stubs={"fetch": _FETCH_STUB})

    assert not result.is_error
    assert result.output == '[false, 200, "<html>"]'


async def test_modules_are_searched_by_the_model_and_imported_by_the_code() -> None:
    module = ToolModule("notes_archive", "Old notes", {"find": load, "store": save})
    search = python_tools([], [module])[1]

    async def found(**args: Any) -> str:
        return (await search.execute(ToolContext(deps=None), args)).output

    assert await found(query="") == "notes_archive: Old notes (2 functions)"
    signatures = await found(query="save")
    assert signatures.startswith("# from notes_archive import store\nasync def store(name: str, text: str) -> str:")
    assert "async def find" not in signatures
    # A module with few functions is listed with their signatures.
    listing = await found(query="", module="notes_archive")
    assert listing.startswith("# from notes_archive import find\nasync def find(name: str) -> str:")
    assert "# from notes_archive import store\nasync def store(name: str, text: str) -> str:" in listing

    used = await _run([], 'from notes_archive import find\nawait find("a")', [module])
    assert used.output == "note a"
    assert used.metadata is not None
    assert used.metadata["calls"][0]["name"] == "load"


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
    search = python_tools([], [browser, github, linear])[1]

    async def found(query: str) -> list[str]:
        output = (await search.execute(ToolContext(deps=None), {"query": query})).output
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
    search = python_tools([], [ToolModule("notes_archive", "Old notes", functions)])[1]

    result = await search.execute(ToolContext(deps=None), {"query": "", "module": "notes_archive"})
    listing = result.output.split("\n")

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
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return name

    result = await _run([slow], 'pending = slow("a")\n"finished"')

    assert cancelled.is_set()
    assert not result.is_error
    assert result.output == (
        'finished\n\nCalls cancelled because the code did not await them:\n  1. slow(name="a") -> cancelled'
    )


async def test_long_output_keeps_its_start_and_end_and_is_saved_whole(tmp_path: Path) -> None:
    result = await _run([], 'print("a" * 30000)\nprint("b" * 30000)\n"c" * 30000', output_dir=tmp_path)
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

    result = await _run([view], 'await view("a")')

    assert result.content == [text_block("image a"), image]


async def test_denying_a_nested_call_stops_the_run_and_keeps_the_refusal(tmp_path: Path) -> None:
    hooks = Hooks()
    agent = _agent(tmp_path, [load, save], hooks=hooks)

    @hooks.before_tool
    async def review(ctx: ToolHookContext[None]) -> ToolExecutionResult | None:
        if ctx.tool_name != "save":
            return None
        assert ctx.parent is not None
        assert ctx.parent.tool_input["description"] == "test"
        # What a user's Deny does: stop the run, then refuse the call.
        agent.cancel()
        return ToolExecutionResult(output="error: permission denied by user", is_error=True)

    events = await _chat(agent, _python('print(await load("a"))\nawait save("b", "text")\nprint("not reached")'))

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
        events = await _chat(agent, _python('print("before")\nawait wait_forever()'))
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
        run = ctx.start_call(python, {"description": "wait", "code": "await wait_forever()"})
        await started.wait()
        run.cancel()
        await asyncio.wait([run])
        return "gave up" if run.cancelled() else "finished"

    agent = Agent(model="gpt-5.5", session_dir=tmp_path, session_id="session", tools=[impatient])
    async with asyncio.timeout(5):
        events = await _chat(agent, ("impatient", {}))

    assert cancelled.is_set()
    assert events[-1].type != "cancelled"
    assert _done(events, "call_1/1/1").output == "error: cancelled"
    assert _done(events, "call_1/1").output == "error: cancelled"
    assert _done(events).output == "gave up"


async def test_a_call_that_finished_keeps_its_result_when_the_code_ends_first(tmp_path: Path) -> None:
    @tool
    async def mark() -> str:
        """Leave a mark."""
        return "applied"

    agent = _agent(tmp_path, [mark])
    code = 'import asyncio\npending = mark()\nawait asyncio.sleep(0.05)\n"finished"'
    events: list[Event] = []
    with patch("mycode.agent.get_provider_adapter", return_value=_Provider(_python(code))):
        async for event in agent.achat("go"):
            events.append(event)
            if isinstance(event, ToolDoneEvent) and event.tool_use_id == "call_1/1":
                # The code ends while the call waits for its end to be taken.
                await asyncio.sleep(0.3)

    assert _done(events, "call_1/1").output == "applied"
    done = _done(events)
    assert done.output == "finished"
    assert done.metadata == {
        "calls": [{"name": "mark", "input": {}, "output": "applied", "is_error": False, "metadata": None}],
        "omitted": 0,
        "printed": 8,
        "error": None,
    }


async def test_stopping_the_run_while_failed_code_winds_down_keeps_its_report(tmp_path: Path) -> None:
    cleaning = asyncio.Event()
    release = asyncio.Event()

    @tool(parallel_safe=True)
    async def slow_to_stop() -> str:
        """Take a while to stop."""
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
        await asyncio.sleep(0.01)
        return "started"

    agent = _agent(tmp_path, [slow_to_stop, started])

    async def stop() -> None:
        await cleaning.wait()
        agent.cancel()
        await asyncio.sleep(0.01)
        release.set()

    stopper = asyncio.create_task(stop())
    code = 'pending = slow_to_stop()\nprint(await started())\nraise ValueError("broken")'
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
