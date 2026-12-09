"""MCP client: the servers set in ``mcp.servers``, their tools as :class:`ToolSpec` values.

Each connection lives in one task that enters the transport and client
contexts, serves until it is closed, and exits them itself, as the MCP SDK
requires. :class:`McpHub` holds the connections of the process.
"""

from __future__ import annotations

import asyncio
import json
import keyword
import logging
import re
from base64 import b64decode, b64encode
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx2
from mcp import Client, MCPError, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CONNECTION_CLOSED, CallToolResult, ImageContent, TextContent, Tool

from mycode.messages import ImageBlock, TextBlock, image_block, text_block
from mycode.tools import ToolContext, ToolExecutionResult, ToolSpec
from mycode_cli.config import (
    McpServerConfig,
    Settings,
    mcp_module_name,
    resolve_env_refs,
    resolve_mycode_home,
)
from mycode_cli.tools import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, fit_image
from mycode_cli.web_tools import truncate_head
from mycode_cli.workspace import CliDeps

if TYPE_CHECKING:
    from mycode_cli.codemode import ToolModule

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 30
# A server that failed to connect is tried again by the first ``servers()``
# call after this many seconds, or at once when its config changes.
RETRY_AFTER_SECONDS = 60
# Providers reject longer tool names.
MAX_TOOL_NAME_LENGTH = 64

# Connection identity: server name, its config as JSON, and the working
# directory a stdio server starts in (``None`` for a URL server).
type _Key = tuple[str, str, str | None]


@dataclass(frozen=True)
class McpServer:
    """A connected MCP server and its tools."""

    # The config key.
    name: str
    # One line for the model: config ``description``, else what the server says it is.
    description: str
    # Each named ``mcp__<name>__<tool>``.
    tools: tuple[ToolSpec, ...]

    def module(self) -> ToolModule:
        """The tools as Python module ``mcp_<name>`` for code mode: function name -> tool."""

        # Only code mode loads the interpreter.
        from mycode_cli.codemode import ToolModule

        prefix = f"mcp__{self.name}__"
        functions: dict[str, ToolSpec] = {}
        for spec in self.tools:
            base = re.sub(r"[^A-Za-z0-9_]", "_", spec.name.removeprefix(prefix))
            if not base or base[0].isdigit():
                base = "_" + base
            if keyword.iskeyword(base):
                base += "_"
            function, n = base, 2
            while function in functions:
                function, n = f"{base}_{n}", n + 1
            functions[function] = spec
        return ToolModule(name=mcp_module_name(self.name), description=self.description, tools=functions)


class McpHub:
    """The MCP servers of this process: connected on first use, shared by every agent, closed with aclose()."""

    def __init__(self) -> None:
        # Server name -> why its last connection attempt failed; removed once it connects.
        self.failures: dict[str, str] = {}
        self._connections: dict[_Key, _Connection] = {}
        self._retry_at: dict[_Key, float] = {}
        self._closed = False

    async def servers(self, settings: Settings) -> list[McpServer]:
        """The connected servers of ``settings.mcp.servers`` in config order; ones that fail are left out."""

        results = await asyncio.gather(
            *(self._server(name, config, settings.cwd) for name, config in settings.mcp.servers.items())
        )
        return [server for server in results if server is not None]

    async def _server(self, name: str, config: McpServerConfig, cwd: str) -> McpServer | None:
        key: _Key = (name, json.dumps(asdict(config), sort_keys=True), cwd if config.command else None)
        connection = self._connections.get(key)
        stale = None
        if connection is not None and connection.server is not None and not connection.alive:
            # The server went away: connect again, then stop the old connection.
            stale, connection = self._connections.pop(key), None
        if connection is None and not self._closed and monotonic() >= self._retry_at.get(key, 0):
            connection = self._connections[key] = _Connection(name, config, cwd)
        if stale is not None:
            await stale.close()
        if connection is None:
            return None

        await connection.ready.wait()
        if connection.server is not None:
            self.failures.pop(name, None)
            return connection.server
        # Concurrent callers wait on the same attempt; the first one to wake records the failure.
        if self._connections.get(key) is connection:
            del self._connections[key]
            self._retry_at[key] = monotonic() + RETRY_AFTER_SECONDS
            self.failures[name] = connection.error or "connection failed"
            logger.warning("MCP server %r is unavailable: %s", name, self.failures[name])
        return None

    async def aclose(self) -> None:
        """Close the connections. A closed hub opens no more of them."""

        self._closed = True
        connections = list(self._connections.values())
        self._connections.clear()
        await asyncio.gather(*(connection.close() for connection in connections))


class _Connection:
    """One server connection, owned by its own task."""

    def __init__(self, name: str, config: McpServerConfig, cwd: str) -> None:
        self.name = name
        self.config = config
        self.cwd = cwd
        # Set once the attempt to connect ends: ``server`` on success, else ``error``.
        self.ready = asyncio.Event()
        self.server: McpServer | None = None
        self.error: str | None = None
        # Whether calls go through: false until connected, and once closed or a call finds
        # the server gone. The hub replaces a connected server that is no longer alive.
        self.alive = False
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"mcp-{name}")

    async def _run(self) -> None:
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                    client = await self._open(stack)
                    self.server = await self._load(client)
                self.alive = True
                self.ready.set()
                await self._stop.wait()
        except Exception as exc:
            if self.ready.is_set():
                logger.warning("MCP server %r: connection ended: %s", self.name, _describe(exc))
            else:
                self.error = _describe(exc)
                self.ready.set()
        finally:
            self.alive = False

    async def _open(self, stack: AsyncExitStack) -> Client:
        config = self.config
        label = f"mcp.servers.{self.name}"
        if config.command is not None:
            path = resolve_mycode_home() / "logs" / f"mcp-{self.name}.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            # The server's stderr goes here rather than to the terminal the TUI draws on.
            errlog = stack.enter_context(path.open("a", encoding="utf-8"))
            errlog.write(f"--- {datetime.now(UTC).isoformat()} {config.command} {' '.join(config.args)}\n")
            errlog.flush()
            params = StdioServerParameters(
                command=config.command,
                args=list(config.args),
                env=resolve_env_refs(config.env, f"{label}.env"),
                cwd=self.cwd,
            )
            transport = stdio_client(params, errlog=errlog)
        else:
            assert config.url is not None
            http = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=resolve_env_refs(config.headers, f"{label}.headers"),
                    # Reads wait up to the tool call timeout: a call's response can be silent that long.
                    timeout=httpx2.Timeout(30.0, read=max(300.0, config.timeout)),
                )
            )
            transport = streamable_http_client(config.url, http_client=http)
        return await stack.enter_async_context(Client(transport, mode="auto"))

    async def _load(self, client: Client) -> McpServer:
        tools: list[Tool] = []
        cursor: str | None = None
        while True:
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if cursor is None:
                break

        specs: dict[str, ToolSpec] = {}
        for tool in tools:
            spec_name = f"mcp__{self.name}__" + re.sub(r"[^A-Za-z0-9_-]", "_", tool.name)
            if len(spec_name) > MAX_TOOL_NAME_LENGTH:
                logger.warning("MCP server %r: skipping tool %r: name %r is too long", self.name, tool.name, spec_name)
            elif spec_name in specs:
                logger.warning("MCP server %r: skipping tool %r: name %r is taken", self.name, tool.name, spec_name)
            else:
                specs[spec_name] = self._spec(client, tool, spec_name)

        info = client.server_info
        description = self.config.description or (info.description or info.title or info.name if info else self.name)
        return McpServer(name=self.name, description=description, tools=tuple(specs.values()))

    def _spec(self, client: Client, tool: Tool, spec_name: str) -> ToolSpec:
        has_output_schema = tool.output_schema is not None

        async def run(ctx: ToolContext[CliDeps], args: dict[str, Any]) -> ToolExecutionResult:
            if not self.alive:
                return ToolExecutionResult(output=f"error: MCP server {self.name!r} is not connected", is_error=True)
            try:
                result = await client.call_tool(tool.name, args, read_timeout_seconds=self.config.timeout)
            except MCPError as exc:
                if exc.code == CONNECTION_CLOSED:
                    self.alive = False
                return ToolExecutionResult(output=f"error: {exc}", is_error=True)
            return _convert_result(ctx, result, has_output_schema=has_output_schema)

        return ToolSpec(
            name=spec_name,
            description=tool.description or tool.title or tool.name,
            input_schema={**tool.input_schema, "type": "object", "properties": tool.input_schema.get("properties", {})},
            runner=run,
            output_schema=tool.output_schema,
            parallel_safe=bool(tool.annotations and tool.annotations.read_only_hint),
        )

    async def close(self) -> None:
        self.alive = False
        self._stop.set()
        if not self.ready.is_set():
            # Still connecting: abort the attempt.
            self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        if not self.ready.is_set():
            self.error = "closed while connecting"
            self.ready.set()


def _convert_result(
    ctx: ToolContext[CliDeps], result: CallToolResult, *, has_output_schema: bool
) -> ToolExecutionResult:
    texts: list[str] = []
    images: list[ImageBlock] = []
    notes: list[str] = []
    for block in result.content:
        if isinstance(block, TextContent):
            texts.append(block.text)
        elif isinstance(block, ImageContent):
            if not ctx.supports_image_input:
                notes.append("[An image was omitted: the current model does not take image input.]")
                continue
            try:
                data, mime_type = fit_image(b64decode(block.data))
            except ValueError as exc:
                notes.append(f"[An image was omitted: {exc}.]")
                continue
            images.append(image_block(b64encode(data).decode("ascii"), mime_type=mime_type))
        else:
            notes.append(f"[Content of type {block.type} was omitted.]")

    text = "\n".join(texts)
    if not text and result.structured_content is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False)
    visible, truncated_by = truncate_head(text)
    if truncated_by:
        path = ctx.deps.tool_output_dir / f"mcp-{uuid4().hex}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        limit = f"{DEFAULT_MAX_LINES} lines" if truncated_by == "lines" else f"{DEFAULT_MAX_BYTES // 1024}KB"
        notes.append(
            f"[Output truncated: Showing the first {limit}. Full output: {path}. Use read to inspect the rest.]"
        )
    output = "\n\n".join(part for part in (visible, *notes) if part)
    if not output:
        output = "(image)" if images else "(no output)"

    content: list[TextBlock | ImageBlock] | None = [text_block(output), *images] if images else None
    # What code gets from the call: the structured content an output schema describes, else the whole text.
    value: Any = None
    if not result.is_error:
        value = result.structured_content if has_output_schema else text
    return ToolExecutionResult(output=output, value=value, content=content, is_error=result.is_error)


def _describe(exc: BaseException) -> str:
    """Readable text for a connection error; task-group errors are unwrapped to the first cause."""

    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, TimeoutError):
        return f"no response within {CONNECT_TIMEOUT_SECONDS}s"
    return str(exc) or type(exc).__name__
