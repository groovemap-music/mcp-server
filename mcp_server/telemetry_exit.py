"""Bound the exit-time telemetry flush so an unreachable collector cannot hold the process open.

`common.telemetry.shutdown_telemetry(timeout_s)` does not cap the whole operation: the SDK's
batch span processor ignores the force-flush timeout, the tracer provider's shutdown takes
none, and each OTLP export retries with backoff for up to `OTEL_EXPORTER_OTLP_TIMEOUT`
(10 s in the Python SDK). Against a collector that is down, the three exports the exit path
makes (spans, then the metrics flush, then the metrics shutdown) kept a finished stdio session
alive for about 25 seconds, printing every retry on stderr.

This module runs that shutdown on a daemon thread and waits for it at most a configured number
of seconds. If the flush finishes in time, nothing changes. If it does not, the unsent telemetry
is dropped, the SDK's own interpreter-exit hooks (which would re-run the same blocked flush) are
unregistered, and the process exits. Either way the exporters' per-attempt warnings stay off
stderr, and one line reports a flush that failed.
"""

from __future__ import annotations

import atexit
import logging
import math
import sys
import threading
from typing import TYPE_CHECKING

from opentelemetry import metrics, trace


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


SHUTDOWN_TIMEOUT_VARIABLE = "GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT"
"""Seconds the exit path waits for the last spans and metrics to reach the collector."""

DEFAULT_SHUTDOWN_TIMEOUT_S = 2.0

# Every OpenTelemetry SDK and exporter logger is a child of this one.
_OTEL_LOGGER = "opentelemetry"
# Keeps the one stderr line a line: the exporters' messages embed whole urllib3 tracebacks.
_MAX_REASON = 160


def _report(message: str) -> None:
    """Write one line to stderr.

    Not through structlog: its default logger writes to stdout, which is the MCP protocol
    channel of a stdio session both before the transport starts and after it ends.
    """
    sys.stderr.write(f"groovemap-mcp: {message}\n")
    sys.stderr.flush()


def shutdown_timeout_from_env(environ: Mapping[str, str]) -> float:
    """Return the exit-flush bound in seconds, or the default when unset or unusable.

    `0` is allowed and means "do not wait": the exit path drops whatever has not been exported.
    A value that is not a finite, non-negative number is reported once, at startup, and the
    default is used, because a telemetry setting must never stop the server from starting.
    """
    raw = environ.get(SHUTDOWN_TIMEOUT_VARIABLE, "").strip()
    if not raw:
        return DEFAULT_SHUTDOWN_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        _report(f"{SHUTDOWN_TIMEOUT_VARIABLE}={raw!r} is not a non-negative number of seconds; using {DEFAULT_SHUTDOWN_TIMEOUT_S:g}")
        return DEFAULT_SHUTDOWN_TIMEOUT_S
    return value


class _FirstProblem(logging.Handler):
    """Keep the first error (or, failing that, warning) the SDK logs; print nothing."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.error: str | None = None
        self.warning: str | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            lines = record.getMessage().splitlines()
        except Exception:  # a malformed SDK log record must not break the exit path
            lines = []
        message = lines[0] if lines else record.levelname
        if len(message) > _MAX_REASON:
            message = message[: _MAX_REASON - 1] + "…"
        if record.levelno >= logging.ERROR:
            self.error = self.error or message
        else:
            self.warning = self.warning or message

    @property
    def problem(self) -> str | None:
        return self.error or self.warning


def _unregister_exit_hooks() -> None:
    """Stop the SDK providers' atexit hooks from re-running an abandoned flush.

    The SDK registers each provider's `shutdown` with `atexit`. After the flush thread is
    abandoned, that hook would run the same retrying export again in the main thread and hold
    the exit for up to its own 30-second default, so it is removed. `atexit.unregister` is a
    no-op for a callable that was never registered (the API no-op providers).
    """
    for provider in (trace.get_tracer_provider(), metrics.get_meter_provider()):
        shutdown = getattr(provider, "shutdown", None)
        if callable(shutdown):
            atexit.unregister(shutdown)


def flush_telemetry_on_exit(shutdown: Callable[[float], None], timeout_s: float) -> bool:
    """Run `shutdown(timeout_s)`, waiting for it at most `timeout_s` seconds.

    Returns True when telemetry was flushed without the SDK reporting a problem. Otherwise
    writes one line to stderr and returns False; the process can then exit straight away.
    """
    otel_logger = logging.getLogger(_OTEL_LOGGER)
    saved_level, saved_propagate = otel_logger.level, otel_logger.propagate
    capture = _FirstProblem()
    # Collect the SDK's warnings instead of printing them: a collector that is down produces
    # one per retry, and a stdio client sees none of it as useful.
    otel_logger.addHandler(capture)
    otel_logger.setLevel(logging.WARNING)
    otel_logger.propagate = False

    worker = threading.Thread(target=shutdown, args=(timeout_s,), name="groovemap-telemetry-shutdown", daemon=True)
    worker.start()
    worker.join(timeout_s)

    if worker.is_alive():
        # The thread keeps running until the interpreter exits, and may still log; the
        # capture stays installed so none of that reaches stderr.
        _unregister_exit_hooks()
        _report(
            f"telemetry could not be flushed within {timeout_s:g}s, so unsent spans and metrics were dropped "
            f"({capture.problem or 'the collector did not answer'})"
        )
        return False

    otel_logger.removeHandler(capture)
    otel_logger.setLevel(saved_level)
    otel_logger.propagate = saved_propagate
    if capture.problem is not None:
        _report(f"telemetry could not be flushed ({capture.problem})")
        return False
    return True
