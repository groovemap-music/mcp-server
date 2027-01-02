"""The command line, through the real entry point in a subprocess: no live services."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_server import __version__


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-c", "from mcp_server.server import main; main()"]


def _run(*arguments: str, stdin: int = subprocess.DEVNULL) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "OTEL_SDK_DISABLED": "true", "API_BASE_URL": "http://127.0.0.1:9"}
    return subprocess.run(  # noqa: S603 -- this interpreter, fixed arguments
        [*CLI, *arguments], cwd=ROOT, env=environment, stdin=stdin, capture_output=True, text=True, timeout=60, check=False
    )


def test_help_prints_usage_with_environment_settings_and_never_starts() -> None:
    result = _run("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("usage: groovemap-mcp")
    for expected in (
        "--transport",
        "stdio",
        "streamable-http",
        "MCP_HOST",
        "MCP_PORT",
        "MCP_HTTP_TOKEN",
        "API_BASE_URL",
        "GROOVEMAP_CATALOG_APP_TOKEN",
        "GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS",
    ):
        assert expected in result.stdout
    assert "ready" not in result.stdout + result.stderr


def test_version_prints_the_package_version_and_never_starts() -> None:
    result = _run("--version")
    assert result.returncode == 0
    assert result.stdout.strip() == f"groovemap-mcp {__version__}"
    assert "ready" not in result.stdout + result.stderr


@pytest.mark.parametrize("arguments", [("--transport", "http"), ("--transport=sse",), ("--transport",), ("--bogus",)])
def test_unknown_option_or_transport_exits_2_with_usage_on_stderr(arguments: tuple[str, ...]) -> None:
    result = _run(*arguments)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("usage: groovemap-mcp")
    assert "ready" not in result.stderr


def test_a_valid_transport_still_starts_and_stdout_stays_protocol_only() -> None:
    # An open stdin that closes at once ends the stdio session; the server must have come up.
    result = _run("--transport", "stdio", stdin=subprocess.PIPE)
    assert result.returncode == 0
    assert result.stdout == ""
    assert "MCP server ready" in result.stdout + result.stderr
