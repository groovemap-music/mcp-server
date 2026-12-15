"""Bind tool-routing policy to an MCP server instance."""

import json
from contextlib import suppress
from functools import wraps
from typing import TYPE_CHECKING, Any

from mcp.server import MCPServer  # noqa: TC002 -- keeping this tiny boundary concrete is clearer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from mcp_server.telemetry import ToolHandler, instrumented, is_error_result
from mcp_server.tool_routing import DELEGATED_HANDLERS, TOOL_ANNOTATIONS, TOOL_HANDLERS


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def error_result(payload: dict[str, Any]) -> CallToolResult:
    """Return `payload` as an MCP error result: the same JSON text, with `isError` set."""
    return CallToolResult(content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))], is_error=True)


def flag_errors(func: ToolHandler) -> Callable[..., Awaitable[dict[str, Any] | CallToolResult]]:
    """Send a handler's `{"error": ...}` result to the client as an error result.

    The handlers report a refused argument, an unconfigured delegation, or a Catalog API
    failure as a mapping with an `error` key. Without this the SDK would send that mapping
    as an ordinary success, so a client could not tell a failure from data. The payload is
    kept as the result's JSON text, exactly as a success would be sent, rather than raised
    as `ToolError`, whose message the SDK prefixes with `Error executing tool <name>: `.
    """

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any] | CallToolResult:
        result = await func(*args, **kwargs)
        return error_result(result) if is_error_result(result) else result

    return wrapper


def register_tools(server: MCPServer) -> tuple[ToolHandler, ...]:
    """Register all tools in their stable public order and return the instrumented handlers.

    Each tool is registered unstructured: its result goes out once, as JSON text in
    `content`. Every handler returns a free-form `dict`, so a structured copy would carry no
    schema beyond "an object" and would only send the same payload a second time. A result
    carrying an `error` key goes out with `isError` set (see `flag_errors`). Each tool carries
    its MCP annotations from `TOOL_ANNOTATIONS`, which tell a client the reads from the writes.

    The returned handlers are the instrumented ones beneath that boundary, which still return
    the `{"error": ...}` mapping itself, so callers in Python can read it directly.
    """
    handlers = tuple(instrumented(handler.__name__)(handler) for handler in TOOL_HANDLERS)
    for handler in handlers:
        server.tool(name=handler.__name__, annotations=TOOL_ANNOTATIONS[handler.__name__], structured_output=False)(flag_errors(handler))
    return handlers


def withdraw_delegated_tools(server: MCPServer) -> None:
    """Stop offering the delegated tools, for a deployment that has no delegated app token.

    Without the token those tools can only refuse, so advertising them would only offer an
    assistant writes (a consent grant, a recorded event) that the deployment never enabled.
    The handlers keep their own `delegation not configured` refusal as a backstop. Removing a
    tool that is already gone is not an error, so a second run of the lifespan is harmless.
    """
    for handler in DELEGATED_HANDLERS:
        with suppress(ToolError):
            server.remove_tool(handler.__name__)
