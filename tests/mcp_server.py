"""A stdio MCP server for tests/test_mcp.py."""

from __future__ import annotations

import base64
import os
import sys

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel

# A 1x1 PNG.
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=")

server = MCPServer(name="test-server", title="Test Server", version="1.0.0")


class Sum(BaseModel):
    total: int


@server.tool(description="Add two integers.", annotations=ToolAnnotations(read_only_hint=True))
def add(a: int, b: int) -> Sum:
    return Sum(total=a + b)


@server.tool(description="Echo the text.", structured_output=False)
def echo(text: str) -> str:
    return text


@server.tool(description="Always fails.")
def fail() -> str:
    raise ToolError("this tool always fails")


@server.tool(description="A picture with a caption.", structured_output=False)
def picture() -> list[str | Image]:
    return ["a picture", Image(data=PNG, format="png")]


@server.tool(description="Many lines.", structured_output=False)
def lines(count: int) -> str:
    return "\n".join(f"line {n}" for n in range(count))


@server.tool(description="The server's working directory and MCP_TEST_TOKEN.", structured_output=False)
def environment() -> str:
    return f"{os.getcwd()} {os.environ.get('MCP_TEST_TOKEN')}"


@server.tool(description="Exit the server process.", structured_output=False)
def crash() -> str:
    os._exit(3)


@server.tool(name="get-item.v2", description="A name with characters providers reject.", structured_output=False)
def get_item() -> str:
    return "item"


@server.tool(
    name="get-item_v2", description="The same tool name as get-item.v2 once sanitized.", structured_output=False
)
def get_item_again() -> str:
    return "item"


@server.tool(name="get_item_v2", description="The same function name as get-item.v2.", structured_output=False)
def get_item_once_more() -> str:
    return "item"


@server.tool(name="class", description="A Python keyword.", structured_output=False)
def class_() -> str:
    return "class"


@server.tool(name="x" * 60, description="A name too long once prefixed.", structured_output=False)
def long_name() -> str:
    return "long"


if __name__ == "__main__":
    print("test server starting", file=sys.stderr, flush=True)
    server.run("stdio")
