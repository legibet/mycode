"""Code mode: the ``python`` and ``search_tools`` tools.

In code mode the model is given ``python`` in place of other tools and reaches
them by writing code that calls them as functions. The code runs in Monty, a
sandboxed Python interpreter with no file, network or process access of its
own, and every function call in it is a nested tool call made through
``ToolContext.start_call``: it passes the agent's hooks, has its own events,
and ends with the code that made it. ``search_tools`` gives the model the
signatures of the functions that ``python`` does not list.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import keyword
import math
import re
import textwrap
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO
from uuid import uuid4

from pydantic_monty import (
    AsyncMonty,
    ExternalModule,
    MontyError,
    MontyRuntimeError,
    MontyTypingError,
    ResourceLimits,
)

from mycode.messages import ImageBlock, text_block
from mycode.tools import ToolContext, ToolExecutionResult, ToolSpec, tool
from mycode_cli.workspace import CliDeps

_LIMITS: ResourceLimits = {
    # Time spent running the code itself; waiting for a tool call does not count.
    "max_feed_duration_secs": 30.0,
    "max_memory": 256 * 1024 * 1024,
    # Every tool call is a suspension. Monty cannot lift this cap, so it is set out of the way.
    "max_suspensions": 100_000,
}

# Characters of printed text kept for the model: the first and the last half of it. Longer text is saved to a file.
_OUTPUT_LIMIT = 50_000
_TRACEBACK_LIMIT = 10_000
# Calls recorded one by one, for the failure report and the UI; later ones are only counted.
_RECORDED_CALLS = 100
# Bounds on the call records kept in the result's metadata.
_RECORD_STRING_LIMIT = 2_000
_RECORDS_LIMIT = 100_000
_MAX_IMAGES = 8
_SEARCH_RESULTS = 8
# Bounds on the listing of a module with more functions than that: the functions listed, and the characters of one line.
_LISTED_FUNCTIONS = 100
_LISTED_LINE_LIMIT = 120

_STUB_IMPORTS = (
    "from collections.abc import Mapping, Sequence\n"
    "from typing import Any, Literal, NotRequired, TypedDict, overload\n\n"
)

_DESCRIPTION = """\
Run Python code that calls the tools listed below as functions. Only those tools are callable inside the code. \
Call every other tool directly.

- Combine related steps into one run. Use `await` at the top level, and run independent calls together with \
`await asyncio.gather(a(), b())`. `asyncio` is already imported. `gather` takes no keyword arguments, and \
`asyncio` has no tasks, timeouts, or semaphores.
- Await every call. Any call still pending when the code ends is cancelled.
- Every run starts a new interpreter. No variables carry over from earlier calls.
- The interpreter is a sandboxed subset of Python with no file, network, or process access and no \
third-party packages. Standard modules such as `json`, `re`, `math`, `datetime`, `collections`, and \
`itertools` can be imported.
- The code is type-checked against the signatures before it runs. When the check fails, nothing is executed.
- A tool call that fails raises `RuntimeError` with the tool's error text. When the code fails, calls that \
already ran are not undone and are listed in the result. To let one call in a `gather` fail, wrap it in an \
`async def` that catches the error.
- The result is what the code prints, followed by the value of its last expression. Print or return only what \
you need to read. If the output exceeds 50,000 characters, you get the start and end along with the path to \
a file containing the full output.
"""

_MODULES_DESCRIPTION = """\
Modules:

Import a module with `from {example} import <function>`. Signatures are not listed here. Look them up with \
`search_tools` before you write the code.
"""

_SEARCH_DESCRIPTION = """\
Find functions in the modules of the `python` tool by words in their names and descriptions. It returns the \
signatures of the best matches, each under its import line. Pass an empty query to list all modules, or pass \
an empty query with `module` to list that module's functions, with their signatures when there are few.\
"""


# ---------------------------------------------------------------------------
# Tools as Python functions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolModule:
    """Tools that the code imports as one Python module.

    Their signatures are not shown to the model up front; it gets them from
    the ``search_tools`` tool.
    """

    # The Python module name.
    name: str
    # One line telling the model what the module is for.
    description: str
    # Function name in the module -> tool.
    tools: Mapping[str, ToolSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class _Function:
    """One tool as the Python function the code calls."""

    name: str
    spec: ToolSpec
    # Its signature and docstring, with the TypedDicts they use: what the model reads.
    stub: str
    # Its signature for the type checker, with looser parameter types than ``stub`` shows (``_Types``).
    check: str
    # Parameter names a script may pass by position, in order.
    positional: tuple[str, ...]
    # Python parameter name -> property of the tool's input schema.
    properties: Mapping[str, str]
    # Optional parameters the schema does not allow ``None`` for: a ``None`` there means "not given".
    unset_by_none: frozenset[str] = frozenset()
    # The input schema takes properties it does not name: other keyword arguments go through as they are.
    open: bool = False

    def arguments(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        """The tool input for a call written as ``name(*args, **kwargs)``."""

        if len(args) > len(self.positional):
            raise TypeError(f"{self.name}() takes at most {len(self.positional)} positional arguments")
        given = dict(zip(self.positional, args, strict=False)) | kwargs
        if not self.open and (unknown := sorted(given.keys() - self.properties.keys())):
            raise TypeError(f"{self.name}() got an unexpected argument {unknown[0]!r}")
        return {
            self.properties.get(name, name): value
            for name, value in given.items()
            if not (value is None and name in self.unset_by_none)
        }


class _Types:
    """Python type expressions for the JSON schemas of one function.

    Object schemas become TypedDict classes, collected in ``classes``. Their
    names start with ``prefix`` and stay out of ``taken``, the names already
    used in the namespace the function lives in.

    With ``loose`` the types are those the type checker requires of an
    argument: any mapping for an object and any sequence for an array. A dict
    that reaches a call through a variable is inferred as ``dict[str, str]``,
    which is no TypedDict, so the exact types would refuse code that runs.
    What is in the dict is then checked only when the call is made: by the
    tool, or for an MCP tool by its server.
    """

    def __init__(self, prefix: str, taken: set[str], *, loose: bool = False) -> None:
        self.prefix = prefix
        self.taken = taken
        self.loose = loose
        self.classes: list[str] = []
        self._refs: dict[tuple[int, str], tuple[str, ...]] = {}

    def of(self, schema: Any, name: str, root: Mapping[str, Any], refs: tuple[str, ...] = ()) -> tuple[str, ...]:
        """The type of ``schema`` as the members of a union.

        ``name`` names the classes it needs and ``root`` resolves its ``$ref``.
        """

        if not isinstance(schema, Mapping):
            return ("Any",)
        if isinstance(ref := schema.get("$ref"), str):
            target = _resolve_ref(root, ref)
            # A recursive schema ends at the first repeat.
            if target is None or ref in refs:
                return ("Any",)
            if (id(root), ref) not in self._refs:
                self._refs[id(root), ref] = self.of(target, ref.rsplit("/", 1)[-1], root, (*refs, ref))
            return self._refs[id(root), ref]
        if "const" in schema:
            return _literal([schema["const"]])
        if isinstance(values := schema.get("enum"), list):
            return _literal(values)
        for key in ("anyOf", "oneOf"):
            if isinstance(options := schema.get(key), list):
                return tuple(member for option in options for member in self.of(option, name, root, refs))
        kind = schema.get("type")
        if isinstance(kind, list):
            return tuple(member for item in kind for member in self.of({**schema, "type": item}, name, root, refs))
        match kind:
            case "string":
                return ("str",)
            case "integer":
                return ("int",)
            case "number":
                return ("float",)
            case "boolean":
                return ("bool",)
            case "null":
                return ("None",)
            case "array":
                items = _union(self.of(schema.get("items"), name, root, refs))
                return (f"Sequence[{items}]" if self.loose else f"list[{items}]",)
            case "object":
                return ("Mapping[str, Any]" if self.loose else self._object(schema, name, root, refs),)
        return ("Any",)

    def _object(self, schema: Mapping[str, Any], name: str, root: Mapping[str, Any], refs: tuple[str, ...]) -> str:
        properties = schema.get("properties")
        # A TypedDict has exactly the keys it names, and a class body cannot name every key.
        if (
            not isinstance(properties, Mapping)
            or not properties
            or schema.get("additionalProperties") not in (None, False)
            or not all(map(_is_identifier, properties))
        ):
            return "dict[str, Any]"
        required = set(schema.get("required") or ())
        lines: list[str] = []
        for key, prop in properties.items():
            if isinstance(prop, Mapping) and isinstance(description := prop.get("description"), str):
                lines.append(f"    # {' '.join(description.split())}")
            kind = _union(self.of(prop, f"{name}_{key}", root, refs))
            lines.append(f"    {key}: {kind if key in required else f'NotRequired[{kind}]'}")

        base = _camel(name)
        if not base.startswith(self.prefix):
            base = self.prefix + base
        class_name, count = base, 1
        while class_name in self.taken:
            count += 1
            class_name = f"{base}{count}"
        self.taken.add(class_name)
        self.classes.append(f"class {class_name}(TypedDict):\n" + "\n".join(lines) + "\n")
        return class_name


def _resolve_ref(root: Mapping[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        return None
    node: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(node, Mapping):
            return None
        node = node.get(part.replace("~1", "/").replace("~0", "~"))
    return node


def _constant(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False) if isinstance(value, str) else repr(value)


def _literal(values: list[Any]) -> tuple[str, ...]:
    """The union members for one of ``values``. ``None`` is a member of its own, like a ``null`` type."""

    if not values or not all(value is None or isinstance(value, (str, int, bool)) for value in values):
        return ("Any",)
    constants = [_constant(value) for value in values if value is not None]
    return (
        *([f"Literal[{', '.join(constants)}]"] if constants else []),
        *(["None"] if len(constants) < len(values) else []),
    )


def _union(members: Iterable[str]) -> str:
    unique = list(dict.fromkeys(members))
    return "Any" if "Any" in unique or not unique else " | ".join(unique)


def _is_identifier(name: str) -> bool:
    return name.isidentifier() and not keyword.iskeyword(name)


def _camel(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in re.split(r"[^0-9A-Za-z]+", name) if part)


def _docstring(description: str, schemas: Mapping[str, Any], properties: Mapping[str, str]) -> str:
    """The docstring of a tool's function: its description and those of its parameters."""

    lines = [description.strip()]
    described = [
        f"    {name}: {' '.join(description.split())}"
        for name, prop in properties.items()
        if isinstance(schema := schemas[prop], Mapping)
        and isinstance(description := schema.get("description"), str)
        and description.strip()
    ]
    if described:
        lines += ["", "Args:", *described]
    body = "\n".join(lines).replace("\\", "\\\\").replace('"""', "'''")
    return f'"""{body}\n"""' if "\n" in body else f'"""{body}"""'


def _function(name: str, spec: ToolSpec, taken: set[str], stub: str | None = None) -> _Function:
    """Build the function ``name`` for ``spec``; ``taken`` holds the class names of its namespace.

    ``stub`` is Python source that replaces the generated signature.
    """

    root = inputs = spec.input_schema
    if isinstance(ref := root.get("$ref"), str) and isinstance(target := _resolve_ref(root, ref), Mapping):
        inputs = target
    schemas: Mapping[str, Any] = inputs.get("properties") or {}

    if stub is not None:
        definitions = [
            node for node in ast.parse(stub).body if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        ]
        # A stub that drifts from the schema would show the model a different tool than the one that runs.
        if not definitions or any(
            not isinstance(definition, ast.AsyncFunctionDef) or definition.name != name for definition in definitions
        ):
            raise ValueError(f"stub of {name!r} must define only 'async def {name}'")
        if any(d.args.posonlyargs or d.args.vararg or d.args.kwarg for d in definitions):
            raise ValueError(f"stub of {name!r} can only take plain and keyword-only parameters")
        declared = {arg.arg for d in definitions for arg in (*d.args.args, *d.args.kwonlyargs)}
        if declared != set(schemas):
            raise ValueError(f"stub of {name!r} does not declare the parameters of the tool's input schema")
        # A positional argument is bound before the overload is known.
        if len({tuple(arg.arg for arg in definition.args.args) for definition in definitions}) > 1:
            raise ValueError(f"overloads in the stub of {name!r} must take the same positional parameters")

        # The stub gives the signatures; the docstring still comes from the tool, on the last definition.
        same = {prop: prop for prop in schemas}
        last, body = definitions[-1], definitions[-1].body[0]
        lines = stub.splitlines()
        signature_end = lines[body.lineno - 1].encode()[: body.col_offset].decode().rstrip()
        source = "\n".join(
            [
                *lines[: body.lineno - 1],
                *([signature_end] if signature_end else []),
                textwrap.indent(_docstring(spec.description, schemas, same), " " * (last.col_offset + 4)),
                *lines[body.end_lineno or body.lineno :],
            ]
        )
        positional = tuple(arg.arg for arg in definitions[0].args.args)
        source = source.strip() + "\n"
        return _Function(name, spec, source, source, positional, same)

    types, loose = _Types(_camel(name), taken), _Types(_camel(name), taken, loose=True)
    required = set(inputs.get("required") or ())
    properties: dict[str, str] = {}
    unset_by_none: set[str] = set()
    # The parameters as the model reads them and as the type checker holds a call to them.
    shown: list[str] = []
    checked: list[str] = []
    # Required parameters first, as Python needs.
    for prop in sorted(schemas, key=lambda prop: prop not in required):
        parameter = re.sub(r"\W", "_", prop)
        if not parameter or parameter[0].isdigit():
            parameter = f"_{parameter}"
        while keyword.iskeyword(parameter) or parameter in properties:
            parameter += "_"
        properties[parameter] = prop

        schema = schemas[prop]
        members = types.of(schema, prop, root)
        default = schema.get("default") if isinstance(schema, Mapping) else None
        # What an optional parameter adds to its type and to its declaration.
        none: tuple[str, ...] = ()
        value = ""
        if prop not in required:
            if isinstance(default, (str, int, float, bool)):
                value = f" = {_constant(default)}"
            else:
                if not {"Any", "None"} & set(members):
                    unset_by_none.add(parameter)
                none, value = ("None",), " = None"
        shown.append(f"{parameter}: {_union([*members, *none])}{value}")
        checked.append(f"{parameter}: {_union([*loose.of(schema, prop, root), *none])}{value}")
    extra = inputs.get("additionalProperties")
    open_ = extra not in (None, False)
    if open_:
        rest = "kwargs"
        while rest in properties:
            rest += "_"
        shown.append(f"**{rest}: {'Any' if extra is True else _union(types.of(extra, rest, root))}")
        checked.append(f"**{rest}: {'Any' if extra is True else _union(loose.of(extra, rest, root))}")

    result = "str"
    if spec.output_schema is not None:
        result = _union(types.of(spec.output_schema, "result", spec.output_schema))

    def signature(parameters: list[str]) -> str:
        line = f"async def {name}({', '.join(parameters)}) -> {result}:"
        if len(line) > 100:
            line = f"async def {name}(\n" + "".join(f"    {p},\n" for p in parameters) + f") -> {result}:"
        return line

    docstring = textwrap.indent(_docstring(spec.description, schemas, properties), "    ")
    return _Function(
        name,
        spec,
        stub="\n".join([*types.classes, signature(shown), docstring]) + "\n",
        check="\n".join([*types.classes, signature(checked) + " ..."]) + "\n",
        positional=tuple(properties),
        properties=properties,
        unset_by_none=frozenset(unset_by_none),
        open=open_,
    )


@dataclass(frozen=True)
class _Module:
    name: str
    description: str
    functions: Mapping[str, _Function]

    @property
    def check(self) -> str:
        """The module as the type checker sees it."""

        return _STUB_IMPORTS + "\n".join(function.check for function in self.functions.values())


def _search_tools(modules: Mapping[str, _Module], query: str, module: str | None = None) -> str:
    if module is not None and module not in modules:
        return f"No module named {module!r}. Modules: {', '.join(modules)}"
    searched = [modules[module]] if module is not None else list(modules.values())
    functions = [(found, function) for found in searched for function in found.functions.values()]

    terms = sorted(_words(query))
    if terms:
        functions = _ranked(functions, terms)
        if not functions:
            return f"No function matches {query!r}. Use fewer or other words, or list a module with an empty query."
    elif module is None:
        return "\n".join(f"{m.name}: {m.description} ({len(m.functions)} functions)" for m in searched)
    elif len(functions) > _SEARCH_RESULTS:
        # More functions than a search returns: one line each.
        lines = [
            _brief_text(f"{function.name}: {_first_line(function.spec.description)}", _LISTED_LINE_LIMIT)
            for _, function in functions[:_LISTED_FUNCTIONS]
        ]
        if (more := len(functions) - _LISTED_FUNCTIONS) > 0:
            lines.append(f"{more} more functions not listed; search the module with words.")
        return "\n".join(lines)

    # The matches, or every function of a module that has few, with their signatures.
    parts = [f"# from {found.name} import {function.name}\n{function.stub}" for found, function in functions]
    if (more := len(parts) - _SEARCH_RESULTS) > 0:
        parts[_SEARCH_RESULTS:] = [f"# {more} more matches not shown; use more specific words."]
    return "\n".join(parts)


def _words(text: str) -> set[str]:
    """The words of ``text`` in lower case; a name in snake or camel case gives the words it is made of."""

    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    # A letter outside ASCII is a word of its own: Chinese has no spaces between words.
    return set(re.findall(r"[a-z0-9]+|[^\W\x00-\x7f]", spaced))


def _ranked(functions: list[tuple[_Module, _Function]], terms: list[str]) -> list[tuple[_Module, _Function]]:
    """Those of ``functions`` that a term is found in, best first.

    A term is found in a text that has it as a word, or that has a longer word
    starting with it when the term has four letters or more ("issue" finds
    "issues"). A term in the function's name counts twice, one in its
    description or in the name of its module once.
    """

    def has(words: set[str], term: str) -> bool:
        return term in words or (len(term) >= 4 and any(word.startswith(term) for word in words))

    texts = [
        (_words(function.name), _words(function.spec.description) | _words(module.name))
        for module, function in functions
    ]
    scores = [0.0] * len(functions)
    for term in terms:
        counts = [2 * has(name, term) + has(rest, term) for name, rest in texts]
        found = sum(count > 0 for count in counts)
        # A term found in few functions tells them apart, one found in most does not: the IDF of BM25.
        weight = math.log(1 + (len(functions) - found + 0.5) / (found + 0.5))
        for index, count in enumerate(counts):
            scores[index] += count * weight
    order = sorted(range(len(functions)), key=lambda index: (-scores[index], functions[index][1].name))
    return [functions[index] for index in order if scores[index]]


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------


@dataclass
class _Call:
    """What is kept of one nested call: enough to report it, bounded in size."""

    name: str
    input: dict[str, Any]
    parallel_safe: bool
    # None while the call is running.
    status: str | None = None
    output: str = ""
    metadata: dict[str, Any] | None = None


@dataclass
class _Run:
    """The state of one ``python`` call."""

    ctx: ToolContext[CliDeps]
    # Printed text, bounded as it arrives.
    head: str = ""
    tail: str = ""
    omitted: int = 0
    # The file that holds all of the printed text, once head and tail no longer do.
    full_output: Path | None = None
    _output_file: TextIO | None = None
    calls: list[_Call] = field(default_factory=list)
    # Calls made after the recorded ones, by status.
    unrecorded: dict[str, int] = field(default_factory=dict)
    images: list[ImageBlock] = field(default_factory=list)
    # One task per nested call still running. They are this run's to end:
    # Monty leaves a call running when the code fails or never awaited it.
    tasks: set[asyncio.Future[ToolExecutionResult]] = field(default_factory=set)
    closed: bool = False

    def write(self, text: str) -> None:
        if self._output_file is None and len(self.head) + len(self.tail) + len(text) > _OUTPUT_LIMIT:
            self.full_output = self.ctx.deps.tool_output_dir / f"python-{uuid4().hex}.txt"
            self.full_output.parent.mkdir(parents=True, exist_ok=True)
            self._output_file = self.full_output.open("w", encoding="utf-8")
            self._output_file.write(self.head + self.tail)
        if self._output_file is not None:
            self._output_file.write(text)
        half = _OUTPUT_LIMIT // 2
        room = half - len(self.head)
        if room > 0:
            self.head += text[:room]
            text = text[room:]
        if text:
            tail = self.tail + text
            self.omitted += max(0, len(tail) - half)
            self.tail = tail[-half:]

    def write_value(self, value: Any) -> None:
        """Add the value of the code's last expression, on a line of its own."""

        if value is None:
            return
        if isinstance(value, str):
            text = value
        else:
            try:
                text = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                # A set, bytes, a date: the interpreter's values are not all JSON.
                text = repr(value)
        last = (self.tail or self.head)[-1:]
        self.write(("\n" if last and last != "\n" else "") + text)

    def print(self, _stream: str, text: str) -> None:
        self.write(text)
        if self.ctx.emit is not None:
            self.ctx.emit(text)

    @property
    def printed(self) -> str:
        if not self.omitted:
            return self.head + self.tail
        notice = f"[... {self.omitted} characters of output omitted. Full output: {self.full_output} ...]"
        return f"{self.head}\n{notice}\n{self.tail}"

    def host_function(self, function: _Function) -> Callable[..., Any]:
        async def call(*args: Any, **kwargs: Any) -> Any:
            if self.closed:
                raise RuntimeError("the code has ended")
            arguments = function.arguments(args, kwargs)
            record = None
            if len(self.calls) < _RECORDED_CALLS:
                record = _Call(function.spec.name, _shortened(arguments), function.spec.parallel_safe)
                self.calls.append(record)
            task = self.ctx.start_call(function.spec, arguments)
            self.tasks.add(task)
            task.add_done_callback(functools.partial(self._settle, record))
            result = await task
            if result.value is not None:
                return result.value
            if result.is_error:
                raise RuntimeError(result.output)
            return result.output

        return call

    def _settle(self, record: _Call | None, task: asyncio.Future[ToolExecutionResult]) -> None:
        """Record how a nested call ended."""

        self.tasks.discard(task)
        if task.cancelled():
            status, output, metadata = "cancelled", "", None
        elif (error := task.exception()) is not None:
            status, output, metadata = "failed", f"error: {error}", None
        else:
            result = task.result()
            status, output, metadata = "failed" if result.is_error else "ok", result.output, result.metadata
            for block in result.content or ():
                if block["type"] == "image" and len(self.images) < _MAX_IMAGES:
                    self.images.append(block)
        if record is None:
            self.unrecorded[status] = self.unrecorded.get(status, 0) + 1
        else:
            record.status = status
            record.output = _shortened(output)
            record.metadata = _shortened(metadata)

    async def finish(self) -> bool:
        """Refuse further calls, give up the ones still running and wait for them.

        A call that had done its work keeps its result. Returns whether this
        run was cancelled while it waited.
        """

        self.closed = True
        pending = list(self.tasks)
        for task in pending:
            task.cancel()
        ended = asyncio.gather(*pending, return_exceptions=True)
        cancelled = False
        while not ended.done():
            try:
                await asyncio.shield(ended)
            except asyncio.CancelledError:
                cancelled = True
        return cancelled

    def report(self, heading: str, *, only: str | None = None) -> str:
        """The calls made, one line each under ``heading``; with ``only``, those of that status."""

        lines: list[str] = []
        index = 0
        while index < len(self.calls):
            call = self.calls[index]
            end = index + 1
            if call.parallel_safe and call.status == "ok":
                # A run of successful calls to one parallel-safe tool changed nothing worth listing.
                while end < len(self.calls) and (self.calls[end].name, self.calls[end].status) == (call.name, "ok"):
                    end += 1
            if only is None or call.status == only:
                if end - index > 1:
                    lines.append(f"  {index + 1}-{end}. {call.name} ({end - index} calls)")
                else:
                    arguments = ", ".join(f"{key}={_brief(value, 60)}" for key, value in call.input.items())
                    line = _brief_text(f"  {index + 1}. {call.name}({arguments})", 160)
                    if call.status == "failed":
                        line += f" -> failed: {_brief_text(_first_line(call.output), 100)}"
                    elif call.status != "ok":
                        line += f" -> {call.status or 'running'}"
                    lines.append(line)
            index = end
        counts = {status: count for status, count in self.unrecorded.items() if only is None or status == only}
        if counts:
            detail = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
            lines.append(f"  ... and {sum(counts.values())} more calls ({detail})")
        return "\n".join([heading, *lines]) if lines else ""

    def close(self) -> None:
        if self._output_file is not None:
            self._output_file.close()
            self._output_file = None

    def result(self, *parts: str, error: str | None = None) -> ToolExecutionResult:
        """The result of the run: the printed text, then ``parts``.

        ``error`` names in one line why the run failed. The metadata lets a UI
        show the run without reading the text written for the model.
        """

        printed = self.printed.strip("\n") if self.printed.strip() else ""
        output = "\n\n".join(part.strip("\n") for part in (printed, *parts) if part.strip()) or "(no output)"
        records: list[dict[str, Any]] = []
        size = 0
        for call in self.calls:
            record = {
                "name": call.name,
                "input": call.input,
                "output": call.output,
                "is_error": call.status != "ok",
                "metadata": call.metadata,
            }
            size += len(json.dumps(record, ensure_ascii=False, default=str))
            if size > _RECORDS_LIMIT:
                break
            records.append(record)
        omitted = len(self.calls) - len(records) + sum(self.unrecorded.values())
        return ToolExecutionResult(
            output=output,
            # The text comes first: replay prefers ``content`` over ``output``.
            content=[text_block(output), *self.images] if self.images else None,
            metadata={"printed": len(printed), "error": error, "calls": records, "omitted": omitted},
            is_error=error is not None,
        )


def _shortened(value: Any) -> Any:
    """``value`` with every long string in it cut, so a call record stays small."""

    if isinstance(value, str):
        return _brief_text(value, _RECORD_STRING_LIMIT)
    if isinstance(value, Mapping):
        return {str(key): _shortened(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_shortened(item) for item in value]
    return value


def _first_line(text: str) -> str:
    return text.strip().partition("\n")[0]


def _brief_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _brief(value: Any, limit: int) -> str:
    try:
        return _brief_text(json.dumps(value, ensure_ascii=False), limit)
    except (TypeError, ValueError):
        return _brief_text(repr(value), limit)


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def python_tools(
    tools: Sequence[ToolSpec], modules: Sequence[ToolModule] = (), *, stubs: Mapping[str, str] | None = None
) -> list[ToolSpec]:
    """Build the tools the model is given for code mode: ``python``, and with ``modules`` ``search_tools``.

    ``python`` runs code that calls other tools as functions. Each of
    ``tools`` becomes a global function named after the tool, with its
    signature in the description of ``python``. ``stubs`` maps such a
    function's name to Python source that replaces its generated signature,
    for what a JSON schema cannot say; an entry for a tool that is not given
    is unused. Each of ``modules`` becomes an importable module, listed in
    the description by name only; the model gets the signatures of its
    functions from ``search_tools``. The descriptions depend only on the
    arguments, so they stay the same for as long as those do.

    Hooks and UIs tell the tools apart by name, so the names must be distinct.
    """

    names = [
        "python",
        "search_tools",
        *(spec.name for spec in tools),
        *(spec.name for m in modules for spec in m.tools.values()),
    ]
    if len(set(names)) != len(names):
        raise ValueError(f"duplicate tool name in specs: {names}")

    global_names: set[str] = set()
    functions: dict[str, _Function] = {}
    for spec in tools:
        if not _is_identifier(spec.name):
            raise ValueError(f"tool name {spec.name!r} cannot be a function name in the code")
        functions[spec.name] = _function(spec.name, spec, global_names, (stubs or {}).get(spec.name))

    reserved = set(functions)
    known: dict[str, _Module] = {}
    for module in modules:
        if module.name in reserved:
            raise ValueError(f"tools and tool modules must have distinct names: {module.name!r} is taken")
        reserved.add(module.name)
        if invalid := [name for name in (module.name, *module.tools) if not _is_identifier(name)]:
            raise ValueError(f"tool module {module.name!r} has a name that is not a Python identifier: {invalid[0]!r}")
        module_names: set[str] = set()
        known[module.name] = _Module(
            name=module.name,
            description=" ".join(module.description.split()),
            functions={name: _function(name, spec, module_names) for name, spec in module.tools.items()},
        )

    check_stubs = _STUB_IMPORTS + "\n".join(function.check for function in functions.values())
    description = _DESCRIPTION
    if functions:
        shown = "\n".join(function.stub for function in functions.values())
        description += f"\nFunctions:\n\n```python\n{shown}```\n"
    if known:
        description += "\n" + _MODULES_DESCRIPTION.format(example=next(iter(known)))
        description += "".join(f"- `{module.name}`: {module.description}\n" for module in known.values())

    async def python(ctx: ToolContext[CliDeps], description: str, code: str) -> ToolExecutionResult:
        run = _Run(ctx)
        try:
            lookup: dict[str, Callable[..., Any]] = {name: run.host_function(f) for name, f in functions.items()}

            def loader(module: _Module) -> Callable[[], Awaitable[ExternalModule]]:
                async def load() -> ExternalModule:
                    # Runs when the code imports the module, also while it is only being type-checked.
                    return ExternalModule(
                        {name: run.host_function(function) for name, function in module.functions.items()},
                        stubs=module.check,
                    )

                return load

            value = failure = error = None
            cancelled = False
            try:
                async with (
                    AsyncMonty() as pool,
                    pool.checkout(
                        type_check=True,
                        type_check_stubs=check_stubs,
                        type_check_format="concise",
                        limits=_LIMITS,
                        external_modules={name: loader(module) for name, module in known.items()},
                    ) as session,
                ):
                    # Fed on its own, so that the lines of the code keep their numbers.
                    await session.feed_run("import asyncio")
                    value = await session.feed_run(code, external_lookup=lookup, print_callback=run.print)
            except MontyTypingError as exc:
                diagnostics = exc.display().strip()
                return run.result(
                    f"The code did not pass the check and nothing was executed.\n\n{diagnostics}",
                    error=_first_line(diagnostics),
                )
            except MontyError as exc:
                failure = (exc.display() if isinstance(exc, MontyRuntimeError) else str(exc)).strip()
                # The message can have more lines: that of a failed call is the tool's whole output.
                error = _first_line(str(exc))
                if len(failure) > _TRACEBACK_LIMIT:
                    # The end names the error; the start may be a long chain of frames.
                    failure = "[...]\n" + failure[-_TRACEBACK_LIMIT:]
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                await run.finish()
                raise

            # The code is over, so its calls are: one still running failed with it or was never awaited.
            cancelled = await run.finish() or cancelled
            if cancelled:
                # The cancellation ends here: like bash, return what there is.
                return run.result(
                    "error: cancelled",
                    run.report("Calls made before the cancellation (not undone):"),
                    error="cancelled",
                )
            if failure is not None:
                return run.result(failure, run.report("Calls made before the failure (not undone):"), error=error)
            run.write_value(value)
            return run.result(run.report("Calls cancelled because the code did not await them:", only="cancelled"))
        finally:
            run.close()

    python_tool = tool(
        python,
        name="python",
        description=description,
        parameters={
            "description": "What this run does, in a few words. The user sees it as the title of the call.",
            "code": "The Python code to run.",
        },
        streams_output=True,
    )
    if not known:
        return [python_tool]

    def search_tools(query: str, module: str | None = None) -> str:
        return _search_tools(known, query, module)

    search_tool = tool(
        search_tools,
        description=_SEARCH_DESCRIPTION,
        parameters={
            "query": "Words to look for, separated by spaces. Empty to list.",
            "module": "The module to search or list. All modules when omitted.",
        },
        parallel_safe=True,
    )
    return [python_tool, search_tool]


__all__ = ["ToolModule", "python_tools"]
