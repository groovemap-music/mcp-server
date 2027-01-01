"""Tool-level metrics and tracing for the MCP registry."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from functools import wraps
from time import perf_counter
from typing import TYPE_CHECKING, Any

from common import get_meter, get_tracer
from common.runtime_metrics import SECONDS_DURATION_BUCKETS
from opentelemetry.trace import Status, StatusCode

from mcp_server.failure import ToolFailure


if TYPE_CHECKING:
    from opentelemetry.metrics import Histogram, Meter


ToolHandler = Callable[..., Awaitable[dict[str, Any]]]


def is_error_result(result: object) -> bool:
    """Return whether a tool handler's result is one of this adapter's own failures (a `ToolFailure`).

    A good Catalog API reply that happens to carry an `error` key is data, not a failure.
    """
    return isinstance(result, ToolFailure)


def create_tool_duration_histogram(meter: Meter) -> Histogram:
    """Build groovemap.mcp.tool.duration with seconds-scale boundaries.

    The OpenTelemetry default boundaries (0, 5, 10, 25, ...) are meant for milliseconds, so
    a histogram that records seconds would put nearly every call in the first bucket. The
    runtime's shared SECONDS_DURATION_BUCKETS (0.1 ms to 60 s) fixes that and matches the
    database and messaging histograms.
    """
    return meter.create_histogram(
        "groovemap.mcp.tool.duration",
        unit="s",
        description="MCP tool call duration",
        explicit_bucket_boundaries_advisory=list(SECONDS_DURATION_BUCKETS),
    )


_meter = get_meter("groovemap.mcp-server")
_tool_calls = _meter.create_counter(
    "groovemap.mcp.tool.calls",
    description="MCP tool invocations",
)
_tool_duration = create_tool_duration_histogram(_meter)
_tracer = get_tracer("groovemap.mcp-server")


def instrumented(tool_name: str) -> Callable[[ToolHandler], ToolHandler]:
    """Measure and trace one registered tool without changing its signature."""
    span_name = f"mcp.tool {tool_name}"

    def decorator(func: ToolHandler) -> ToolHandler:
        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            start = perf_counter()
            with _tracer.start_as_current_span(span_name, record_exception=False, set_status_on_exception=False) as span:
                span.set_attribute("tool", tool_name)
                try:
                    result = await func(*args, **kwargs)
                except Exception as exc:
                    duration = perf_counter() - start
                    _tool_calls.add(1, {"tool": tool_name, "outcome": "error"})
                    _tool_duration.record(duration, {"tool": tool_name})
                    span.set_attribute("outcome", "error")
                    span.set_attribute("error.type", type(exc).__name__)
                    span.set_status(Status(StatusCode.ERROR))
                    raise

                duration = perf_counter() - start
                outcome = "error" if is_error_result(result) else "success"
                _tool_calls.add(1, {"tool": tool_name, "outcome": outcome})
                _tool_duration.record(duration, {"tool": tool_name})
                span.set_attribute("outcome", outcome)
                return result

        return wrapper

    return decorator
