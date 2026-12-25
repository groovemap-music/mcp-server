"""The exit-time telemetry flush is bounded, configurable, and quiet when the collector is down."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from mcp.types import LATEST_PROTOCOL_VERSION

import mcp_server.telemetry_exit as telemetry_exit
from mcp_server.telemetry_exit import (
    DEFAULT_SHUTDOWN_TIMEOUT_S,
    SHUTDOWN_TIMEOUT_VARIABLE,
    flush_telemetry_on_exit,
    shutdown_timeout_from_env,
)


if TYPE_CHECKING:
    from collections.abc import Iterator


ROOT = Path(__file__).resolve().parents[1]
SERVER_CODE = "from mcp_server.server import main; main()"


# ---------------------------------------------------------------------------
# The bound's setting
# ---------------------------------------------------------------------------


class TestShutdownTimeoutFromEnv:
    def test_unset_or_blank_uses_the_documented_default(self) -> None:
        assert DEFAULT_SHUTDOWN_TIMEOUT_S == 2.0
        assert shutdown_timeout_from_env({}) == DEFAULT_SHUTDOWN_TIMEOUT_S
        assert shutdown_timeout_from_env({SHUTDOWN_TIMEOUT_VARIABLE: "  "}) == DEFAULT_SHUTDOWN_TIMEOUT_S

    @pytest.mark.parametrize(("raw", "expected"), [("0.5", 0.5), ("5", 5.0), (" 3 ", 3.0), ("0", 0.0)])
    def test_a_non_negative_number_of_seconds_is_used(self, raw: str, expected: float) -> None:
        assert shutdown_timeout_from_env({SHUTDOWN_TIMEOUT_VARIABLE: raw}) == expected

    @pytest.mark.parametrize("raw", ["soon", "-1", "nan", "inf"])
    def test_an_unusable_value_falls_back_with_one_line_on_stderr(self, raw: str, capsys: pytest.CaptureFixture[str]) -> None:
        assert shutdown_timeout_from_env({SHUTDOWN_TIMEOUT_VARIABLE: raw}) == DEFAULT_SHUTDOWN_TIMEOUT_S
        captured = capsys.readouterr()
        # Never stdout: in a stdio session that is the protocol channel.
        assert captured.out == ""
        assert captured.err.count("\n") == 1
        assert SHUTDOWN_TIMEOUT_VARIABLE in captured.err


# ---------------------------------------------------------------------------
# flush_telemetry_on_exit, against stand-in shutdowns
# ---------------------------------------------------------------------------


@pytest.fixture
def otel_logger() -> Iterator[logging.Logger]:
    """The SDK's parent logger, restored after each test even when a flush was abandoned."""
    otel = logging.getLogger("opentelemetry")
    saved = (otel.level, otel.propagate, list(otel.handlers))
    try:
        yield otel
    finally:
        otel.setLevel(saved[0])
        otel.propagate = saved[1]
        otel.handlers[:] = saved[2]


class TestFlushTelemetryOnExit:
    def test_a_clean_flush_passes_the_bound_and_says_nothing(self, otel_logger: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
        received: list[float] = []
        saved = (otel_logger.level, otel_logger.propagate, list(otel_logger.handlers))

        assert flush_telemetry_on_exit(received.append, 1.5) is True

        assert received == [1.5]
        assert capsys.readouterr() == ("", "")
        assert (otel_logger.level, otel_logger.propagate, list(otel_logger.handlers)) == saved

    def test_a_hung_flush_is_abandoned_at_the_bound(
        self, otel_logger: logging.Logger, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        release = threading.Event()
        unregistered: list[Any] = []
        monkeypatch.setattr(telemetry_exit.atexit, "unregister", unregistered.append)
        tracer_provider, meter_provider = MagicMock(), MagicMock()
        monkeypatch.setattr(telemetry_exit.trace, "get_tracer_provider", lambda: tracer_provider)
        monkeypatch.setattr(telemetry_exit.metrics, "get_meter_provider", lambda: meter_provider)

        def hang(_timeout_s: float) -> None:
            logging.getLogger("opentelemetry.exporter.otlp.proto.http.trace_exporter").warning("Transient error, retrying in 1.00s.")
            release.wait(30)

        started = time.monotonic()
        try:
            assert flush_telemetry_on_exit(hang, 0.3) is False
            elapsed = time.monotonic() - started
        finally:
            release.set()

        assert elapsed < 1.5
        # The SDK's own exit hooks would rerun the blocked flush, so both are removed.
        assert unregistered == [tracer_provider.shutdown, meter_provider.shutdown]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.splitlines() == [
            "groovemap-mcp: telemetry could not be flushed within 0.3s, so unsent spans and metrics were dropped "
            "(Transient error, retrying in 1.00s.)"
        ]

    def test_an_export_the_sdk_reports_as_failed_is_one_line_not_every_retry(
        self, otel_logger: logging.Logger, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
    ) -> None:
        exporter_log = logging.getLogger("opentelemetry.exporter.otlp.proto.http.metric_exporter")

        def fail(_timeout_s: float) -> None:
            for _ in range(3):
                exporter_log.warning("Transient error HTTPConnectionPool(...)\nCaused by ... retrying in 1.00s.")
            exporter_log.error("Failed to export metrics batch due to timeout, max retries or shutdown.")

        with caplog.at_level(logging.DEBUG):
            assert flush_telemetry_on_exit(fail, 1.0) is False

        # None of the SDK's records reached the root handlers.
        assert [record for record in caplog.records if record.name.startswith("opentelemetry")] == []
        captured = capsys.readouterr()
        assert captured.out == ""
        assert captured.err.splitlines() == [
            "groovemap-mcp: telemetry could not be flushed (Failed to export metrics batch due to timeout, max retries or shutdown.)"
        ]

    def test_a_long_sdk_message_is_cut_to_one_short_line(self, otel_logger: logging.Logger, capsys: pytest.CaptureFixture[str]) -> None:
        def fail(_timeout_s: float) -> None:
            logging.getLogger("opentelemetry.sdk").error("x" * 1000)

        assert flush_telemetry_on_exit(fail, 1.0) is False

        (line,) = capsys.readouterr().err.splitlines()
        assert line.endswith("…)")
        assert len(line) < 250


# ---------------------------------------------------------------------------
# The reported scenario: a real stdio session with the collector down
# ---------------------------------------------------------------------------

BOUND_S = 1.0
# Interpreter teardown after the bound; generous for a loaded CI runner, far below the old ~21 s.
MARGIN_S = 2.0


def _closed_port() -> int:
    """A loopback port nothing listens on: bound, then released, so a connect is refused."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _send(stdin: IO[bytes], message: dict[str, Any]) -> None:
    stdin.write(json.dumps(message).encode() + b"\n")
    stdin.flush()


def _reply(stdout: IO[bytes], request_id: int) -> dict[str, Any]:
    while True:
        line = stdout.readline()
        assert line, "the server closed stdout before replying"
        message = json.loads(line)
        if message.get("id") == request_id:
            return message


def test_exit_with_the_collector_down_finishes_within_the_bound(tmp_path: Path) -> None:
    """F15: with OTEL_EXPORTER_OTLP_ENDPOINT on a closed port, exit took 26 s and printed every retry."""
    closed = f"http://127.0.0.1:{_closed_port()}"
    inherited = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "MCP_", "GROOVEMAP_", "API_"))}
    environment = {
        **inherited,
        "OTEL_EXPORTER_OTLP_ENDPOINT": closed,
        "API_BASE_URL": closed,
        SHUTDOWN_TIMEOUT_VARIABLE: str(BOUND_S),
    }
    stderr_path = tmp_path / "stderr.txt"
    with stderr_path.open("wb") as stderr:
        process = subprocess.Popen(  # noqa: S603 -- this interpreter, fixed arguments
            [sys.executable, "-c", SERVER_CODE], cwd=ROOT, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr
        )
        try:
            assert process.stdin is not None
            assert process.stdout is not None
            _send(
                process.stdin,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {}, "clientInfo": {"name": "exit-test", "version": "0"}},
                },
            )
            assert "result" in _reply(process.stdout, 1)
            _send(process.stdin, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            # A tool call, so the exit flush has spans as well as metrics to send.
            _send(process.stdin, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_graph_stats", "arguments": {}}})
            assert "result" in _reply(process.stdout, 2)

            process.stdin.close()
            closed_at = time.monotonic()
            process.wait(timeout=45)
            elapsed = time.monotonic() - closed_at
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    assert process.returncode == 0
    assert elapsed < BOUND_S + MARGIN_S, f"exit took {elapsed:.2f}s after stdin closed"
    lines = stderr_path.read_text(encoding="utf-8").splitlines()
    reported = [line for line in lines if "telemetry could not be flushed" in line]
    assert len(reported) == 1, lines
    # The exporter's per-attempt warnings and its final error stay off stderr.
    noise = [line for line in lines if line not in reported and ("Transient error" in line or "retrying" in line or "Failed to export" in line)]
    assert noise == []
