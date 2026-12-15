"""Bind tool-routing policy to an MCP server instance."""

from mcp.server import MCPServer  # noqa: TC002 -- keeping this tiny boundary concrete is clearer

from mcp_server.telemetry import ToolHandler, instrumented
from mcp_server.tool_routing import TOOL_HANDLERS


def register_tools(server: MCPServer) -> tuple[ToolHandler, ...]:
    """Register all tools in their stable public order and return the wrappers.

    Each tool is registered unstructured: its result goes out once, as JSON text in
    `content`. Every handler returns a free-form `dict`, so a structured copy would carry no
    schema beyond "an object" and would only send the same payload a second time.
    """
    return tuple(server.tool(name=handler.__name__, structured_output=False)(instrumented(handler.__name__)(handler)) for handler in TOOL_HANDLERS)
