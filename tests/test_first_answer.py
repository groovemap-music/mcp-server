"""The README's first-answer path: `just smoke` against a Catalog API, and the startup warning without one.

A stranger who follows the README starts a Catalog API, runs the smoke test, and gets `PASS`.
Without a Catalog API the same steps must say so plainly instead of leaving a silent server
whose first call fails. The Catalog API here is the loopback stand-in from `test_wire`.
"""

from __future__ import annotations

import asyncio
import socket
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from structlog.testing import capture_logs

from mcp_server.server import app_lifespan, mcp
from tests.test_wire import catalog, catalog_server  # noqa: F401 -- fixtures


if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.test_wire import Catalog

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def _dead_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


async def _until(condition: Callable[[], bool]) -> None:
    """Wait for the background startup probe to log, up to ten seconds."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.01)
    pytest.fail("the startup probe logged nothing")


def _smoke(api_base_url: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/smoke.py"],
        cwd=ROOT,
        env={"PATH": "/usr/bin:/bin", "API_BASE_URL": api_base_url, "HOME": str(Path.home())},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_documented_smoke_command_exists_and_is_documented() -> None:
    assert "just smoke" in README
    assert "Get a Catalog API" in README
    assert "\nsmoke:\n" in (ROOT / "Justfile").read_text(encoding="utf-8")


@pytest.mark.integration
def test_the_smoke_test_passes_against_a_running_catalog_api(catalog: Catalog) -> None:  # noqa: F811
    result = _smoke(catalog.base_url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.startswith("PASS: initialize and get_graph_stats answered")
    assert [(seen.method, seen.path) for seen in catalog.requests()] == [("GET", "/api/graph/stats")]


@pytest.mark.integration
def test_the_smoke_test_fails_plainly_when_nothing_answers() -> None:
    result = _smoke(_dead_url())

    assert result.returncode == 1
    assert result.stdout.startswith("FAIL: get_graph_stats failed: ")
    assert "Get a Catalog API" in result.stdout


@pytest.mark.asyncio
@pytest.mark.integration
async def test_startup_warns_when_the_catalog_api_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_BASE_URL", _dead_url())
    monkeypatch.setenv("GROOVEMAP_CATALOG_APP_TOKEN", "delegated")
    monkeypatch.setenv("GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS", "on")  # keeps the shared server's delegated tools registered
    with capture_logs() as logs:
        async with app_lifespan(mcp):
            await _until(lambda: any(entry["log_level"] == "warning" for entry in logs))

    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert len(warnings) == 1
    assert "did not answer" in warnings[0]["event"]
    assert "All connection attempts failed" in warnings[0]["reason"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_startup_is_quiet_when_the_catalog_api_answers(monkeypatch: pytest.MonkeyPatch, catalog: Catalog) -> None:  # noqa: F811
    monkeypatch.setenv("API_BASE_URL", catalog.base_url)
    monkeypatch.setenv("GROOVEMAP_CATALOG_APP_TOKEN", "delegated")
    monkeypatch.setenv("GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS", "on")  # keeps the shared server's delegated tools registered
    with capture_logs() as logs:
        async with app_lifespan(mcp):
            await _until(lambda: any("answered" in entry["event"] for entry in logs))
            assert len(catalog.probes()) == 1

    assert [entry for entry in logs if entry["log_level"] == "warning"] == []
    assert any("answered" in entry["event"] for entry in logs)
