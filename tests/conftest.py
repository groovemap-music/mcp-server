"""Shared fixtures for the MCP server test suite."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest


if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture(autouse=True)
def _scrub_otel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every OTEL_* environment variable so tests never inherit shell/CI config.

    Keeps the "endpoint unset" regression path deterministic regardless of what the
    invoking shell or CI runner happens to export, and keeps tests independent of
    each other's environment mutations.
    """
    for name in list(os.environ):
        if name.startswith("OTEL_"):
            monkeypatch.delenv(name, raising=False)


def verb_backed_client() -> MagicMock:
    """Return a mocked `httpx.AsyncClient` whose `stream` is driven by its `get`/`post`/`put` mocks.

    The adapter sends every request through `client.stream(method, url, ...)` so it can stop
    reading an oversized reply. Tests keep stubbing and asserting the verb they mean
    (`client.get = AsyncMock(return_value=...)`, `client.get.call_args`): `stream` awaits the
    matching verb mock with the same URL and keywords and yields the response it returns, so
    each test still sees exactly one call carrying exactly what the adapter sent.
    """
    client = MagicMock(spec=httpx.AsyncClient)

    @asynccontextmanager
    async def stream(method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        yield await getattr(client, method.lower())(url, **kwargs)

    client.stream = stream
    return client


def json_response(json_data: Any, status_code: int = 200) -> httpx.Response:
    """Build a real, readable `httpx.Response` carrying `json_data`."""
    return httpx.Response(status_code, json=json_data, request=httpx.Request("GET", "http://test-api:8004/"))
