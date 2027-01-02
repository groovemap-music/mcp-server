"""Bind tool-routing policy to an MCP server instance."""

import inspect
import json
from contextlib import suppress
from functools import wraps
from typing import TYPE_CHECKING, Any

import structlog
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from mcp_server.catalog_api import DEFAULT_MAX_RESULT_BYTES, MAX_RESULT_BYTES_SETTING, app_context
from mcp_server.telemetry import ToolHandler, instrumented, is_error_result
from mcp_server.tool_routing import DELEGATED_HANDLERS, TOOL_ANNOTATIONS, TOOL_HANDLERS


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.server.mcpserver import Context
    from mcp.types import InputRequiredResult, Tool
    from pydantic_core import ErrorDetails


logger = structlog.get_logger(__name__)

_NOT_SENT = "No request was sent to the Catalog API."
# How much of an unknown argument's name, and how many names, a refusal repeats back.
_NAME_ECHO_CHARS = 64
_NAME_ECHO_COUNT = 10


def compact_json(payload: object) -> str:
    """Serialise `payload` once, with no padding: the text that is sent is the text that is counted.

    Non-ASCII text is kept as it is. A lone surrogate (JSON `"\\ud800"`) cannot be encoded as UTF-8,
    so a payload holding one is written with every non-ASCII character escaped instead: the
    data still arrives, and the text can always be encoded.
    """
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    try:
        text.encode()
    except UnicodeEncodeError:
        return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return text


# The arguments that shrink an answer, when a tool has them.
_NARROWING_ARGUMENTS = ("limit", "max_depth", "types", "media", "country")


def narrowing_advice(func: ToolHandler) -> str:
    """Name the arguments of this tool that shrink its answer, read from its own signature, or say it has none."""
    names = [name for name in inspect.signature(func).parameters if name in _NARROWING_ARGUMENTS]
    if names:
        return f"Narrow the request with {', '.join(names)}."
    return f"{func.__name__} has no argument that narrows its answer, so raise {MAX_RESULT_BYTES_SETTING} in the server's environment if the whole result is needed."


def error_result(payload: dict[str, Any]) -> CallToolResult:
    """Return `payload` as an MCP error result: the same JSON text, with `isError` set."""
    return CallToolResult(content=[TextContent(type="text", text=compact_json(payload))], is_error=True)


def _result_limit(kwargs: dict[str, Any]) -> int:
    """The most bytes one result may send: the running server's setting, else the default for a direct call."""
    try:
        return app_context(kwargs["ctx"]).max_result_bytes
    except KeyError, AttributeError, LookupError:
        return DEFAULT_MAX_RESULT_BYTES


def too_large(size: int, limit: int, advice: str) -> dict[str, Any]:
    """The refusal for a result whose JSON text is over the limit; `advice` says how to narrow the request."""
    return {
        "error": f"Result too large: {size:,} bytes of JSON, over the {limit:,}-byte limit",
        "detail": (
            f"Nothing from it was sent. A reply this size does not fit in an assistant's context. {advice} "
            f"The limit can be raised with {MAX_RESULT_BYTES_SETTING} in the server's environment."
        ),
    }


def flag_errors(func: ToolHandler) -> Callable[..., Awaitable[CallToolResult]]:
    """Send every handler result to the client as one compact JSON text, with `isError` set for a failure.

    The handlers report a refused argument, an unconfigured delegation, or a Catalog API
    failure as a `ToolFailure`. Without this the SDK would send that mapping as an ordinary
    success, so a client could not tell a failure from data. A good reply that has an `error`
    key of its own is data and is sent as a success. The payload is kept as the result's JSON
    text rather than raised as `ToolError`, whose message the SDK prefixes with
    `Error executing tool <name>: `.

    The text is made here, once and without padding, and the size limit is applied to it: the
    bytes counted are the bytes sent. A result over the limit, or one too deeply nested to
    serialise, is refused with an error in the tools' own shape.
    """

    advice = narrowing_advice(func)

    @wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> CallToolResult:
        result = await func(*args, **kwargs)
        if is_error_result(result):
            return error_result(result)
        try:
            text = compact_json(result)
        except RecursionError, ValueError:
            return error_result({"error": "The Catalog API reply is nested too deeply to send", "detail": "Nothing from it was sent."})
        limit = _result_limit(kwargs)
        size = len(text.encode())
        if size > limit:
            logger.warning("Result over the size limit refused", tool=func.__name__, result_bytes=size, limit_bytes=limit)
            return error_result(too_large(size, limit, advice))
        return CallToolResult(content=[TextContent(type="text", text=text)], is_error=False)

    return wrapper


def _plural(rule: str) -> str:
    """Make an item rule read as the entries of a list: "a string of at most 5 characters" -> "strings of at most 5 characters"."""
    return rule.replace("a string", "strings", 1) if rule.startswith("a string") else rule


def _rule(schema: dict[str, Any]) -> str:
    """Say in words what a published argument schema accepts: the rule and the allowed values."""
    if "enum" in schema:
        return "one of " + ", ".join(str(value) for value in schema["enum"])
    if "anyOf" in schema:
        return " or ".join(_rule(option) for option in schema["anyOf"])
    match schema.get("type"):
        case "integer":
            low, high = schema.get("minimum"), schema.get("maximum")
            if low is not None and high is not None:
                return f"a whole number from {low} to {high}"
            if low is not None:
                return f"a whole number of at least {low}"
            return "a whole number"
        case "string":
            digits = schema.get("pattern") == "^0*[1-9][0-9]*$"
            text = "a string of ASCII digits" if digits else "a string"
            return f"{text} of at most {schema['maxLength']:,} characters" if "maxLength" in schema else text
        case "array":
            return f"a list of {_plural(_rule(schema['items']))}" if schema.get("items") else "a list"
        case "boolean":
            return "true or false"
        case "null":
            return "null"
    return "a valid value"


def _problem(error: ErrorDetails, properties: dict[str, Any]) -> tuple[str, str]:
    """The argument one validation error is about, and what is wrong with it, in words."""
    name = str(error["loc"][0]) if error["loc"] else "arguments"
    rule = _rule(properties.get(name, {}))
    if error["type"] == "missing":
        return name, f"Missing {name}: this argument is required and must be {rule}"
    if error["type"] == "value_error" and (cause := error.get("ctx", {}).get("error")) is not None:
        # One of the tool's own validators, which states its rule itself.
        return name, f"Invalid {name}: {cause}"
    where = f" (entry {error['loc'][1]})" if len(error["loc"]) > 1 and isinstance(error["loc"][1], int) else ""
    return name, f"Invalid {name}{where}: must be {rule}"


def argument_error(tool: Tool, exc: ValidationError) -> dict[str, Any]:
    """Turn the SDK's argument-validation failure into the tool's own refusal shape.

    The SDK would send `str(exc)`: pydantic's report, prefixed with `Error executing tool`, naming
    an internal model and linking to errors.pydantic.dev. A model reads this instead: for each
    argument at fault, its name, the rule and the allowed values, worded from the same input
    schema `tools/list` publishes, so the two cannot disagree. The value sent is not repeated.
    """
    properties = tool.input_schema.get("properties", {})
    problems: dict[str, str] = {}
    for error in exc.errors():
        name, problem = _problem(error, properties)
        problems.setdefault(name, problem)
    return {"error": "; ".join(problems.values()), "detail": _NOT_SENT}


def unknown_arguments_error(tool: Tool, unknown: list[str]) -> dict[str, Any]:
    """The refusal for arguments the tool does not take, naming them and the ones it does."""
    shown = [name if len(name) <= _NAME_ECHO_CHARS else name[:_NAME_ECHO_CHARS] + "..." for name in unknown[:_NAME_ECHO_COUNT]]
    more = f" and {len(unknown) - _NAME_ECHO_COUNT:,} more" if len(unknown) > _NAME_ECHO_COUNT else ""
    accepted = list(tool.input_schema.get("properties", {}))
    takes = f"{tool.name} accepts only: {', '.join(accepted)}" if accepted else f"{tool.name} takes no arguments"
    return {"error": f"Unknown argument(s): {', '.join(shown)}{more}. {takes}", "detail": _NOT_SENT}


_UNREADABLE_ANSWER = "accepted elicitation"


def unreadable_confirmation() -> dict[str, Any]:
    """The refusal for an accepted confirmation whose content does not fit the form it answered.

    The SDK would send `Error executing tool <name>: Resolver '<module:function>' received an
    accepted elicitation ...`. Nothing is granted, which is right; this says so the way the
    other refusals do.
    """
    return {
        "error": "consent not granted: the collector's answer could not be read",
        "detail": "The confirmation came back without the answer the form asks for. No request was sent to the Catalog API; the consent decision is unchanged.",
    }


class GrooveMapServer(MCPServer[Any]):
    """The MCP server with this adapter's argument policy at the protocol boundary.

    The SDK builds each tool's argument model itself and gives no way to configure it, so the
    policy lives in the two public methods every client request goes through:

    - `list_tools` publishes every input schema with `additionalProperties: false`;
    - `call_tool` refuses an argument the tool does not take, which the SDK would otherwise
      drop without a word, and sends a failed argument validation as an error result in the
      tools' own `{"error", "detail"}` shape (see `argument_error`) instead of pydantic's text.

    Both refusals come before any handler runs, so no request reaches the Catalog API.
    """

    async def list_tools(self) -> list[Tool]:
        """List the tools, each schema closed to arguments it does not declare."""
        return [tool.model_copy(update={"input_schema": {**tool.input_schema, "additionalProperties": False}}) for tool in await super().list_tools()]

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Context[Any, Any] | None = None) -> CallToolResult | InputRequiredResult:
        """Call a tool, refusing unknown or invalid arguments with an error result that says why."""
        tool = next((tool for tool in await self.list_tools() if tool.name == name), None)
        if tool is not None and (unknown := sorted(set(arguments) - set(tool.input_schema.get("properties", {})))):
            logger.info("🚫 Tool arguments refused", tool=name, unknown_count=len(unknown))
            return error_result(unknown_arguments_error(tool, unknown))
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as exc:
            if tool is not None and not isinstance(exc, UnexpectedToolError) and _UNREADABLE_ANSWER in str(exc):
                logger.info("🚫 Confirmation answer unreadable", tool=name)
                return error_result(unreadable_confirmation())
            if tool is None or isinstance(exc, UnexpectedToolError) or not isinstance(exc.__cause__, ValidationError):
                raise
            # Field names only: the rejected values are the caller's data.
            fields = sorted({str(error["loc"][0]) for error in exc.__cause__.errors() if error["loc"]})
            logger.info("🚫 Tool arguments refused", tool=name, arguments=fields)
            return error_result(argument_error(tool, exc.__cause__))


def register_tools(server: MCPServer[Any]) -> tuple[ToolHandler, ...]:
    """Register all tools in their stable public order and return the instrumented handlers.

    Each tool is registered unstructured: its result goes out once, as JSON text in
    `content`. Every handler returns a free-form `dict`, so a structured copy would carry no
    schema beyond "an object" and would only send the same payload a second time. A result
    carrying an `error` key goes out with `isError` set (see `flag_errors`). Each tool carries
    its MCP annotations from `TOOL_ANNOTATIONS`, which tell a client the reads from the writes.

    The returned handlers are the instrumented ones beneath that boundary, which still return
    the `{"error": ...}` mapping itself, so callers in Python can read it directly.

    The server must be a `GrooveMapServer`: a plain `MCPServer` would publish the tools without
    their argument policy (unknown arguments dropped, pydantic's text for a bad one).
    """
    if not isinstance(server, GrooveMapServer):
        msg = f"register_tools needs a GrooveMapServer, which applies the tools' argument policy; got {type(server).__name__}"
        raise TypeError(msg)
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
