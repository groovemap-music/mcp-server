"""One depth limit of this server's own decides which nested replies are sent, on every platform.

How deep `json.loads` can read, and `json.dumps` can write, depends on the machine's stack: a
100,000-deep reply was refused while reading on macOS but read and then refused while sending
on Linux. The adapter now counts depth itself, right after parsing and without recursion.
"""

import json
from typing import Any

import httpx
import pytest

from mcp_server import catalog_api
from mcp_server.catalog_api import MAX_REPLY_DEPTH, AppContext, api_get, exceeds_depth


REFUSAL = {"error": "API returned a reply nested too deeply to read", "route": "/api/graph/stats"}


def _objects(levels: int) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for _ in range(levels - 1):
        data = {"a": data}
    return data


def _lists(levels: int) -> dict[str, Any]:
    """An object holding `levels - 1` nested lists, `levels` containers in all."""
    inner: Any = []
    for _ in range(levels - 2):
        inner = [inner]
    return {"a": inner}


def _body(levels: int, shape: str) -> bytes:
    """Build the reply text without the recursive encoder, so any depth can be made."""
    if shape == "objects":
        return b'{"a":' * (levels - 1) + b"{}" + b"}" * (levels - 1)
    return b'{"a":' + b"[" * (levels - 1) + b"]" * (levels - 1) + b"}"


async def _reply(body: bytes) -> dict[str, Any]:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, content=body, headers={"content-type": "application/json"}))
    async with httpx.AsyncClient(transport=transport) as client:
        return await api_get(AppContext(client=client, base_url="http://catalog-api"), "/api/graph/stats")


@pytest.mark.parametrize("builder", [_objects, _lists])
def test_the_limit_itself_is_allowed_and_one_level_over_is_not(builder: Any) -> None:
    assert not exceeds_depth(builder(MAX_REPLY_DEPTH))
    assert exceeds_depth(builder(MAX_REPLY_DEPTH + 1))
    assert not exceeds_depth(builder(400))


def test_a_scalar_or_flat_reply_is_not_deep() -> None:
    assert not exceeds_depth(1)
    assert not exceeds_depth({"a": [1, {"b": "c"}]})


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["objects", "lists"])
@pytest.mark.parametrize(("levels", "refused"), [(400, False), (MAX_REPLY_DEPTH, False), (MAX_REPLY_DEPTH + 1, True), (100_000, True)])
async def test_a_reply_is_refused_only_past_the_limit(shape: str, levels: int, refused: bool) -> None:
    result = await _reply(_body(levels, shape))

    if refused:
        assert dict(result) == REFUSAL
    else:
        assert "error" not in result


@pytest.mark.asyncio
async def test_a_reader_that_manages_any_depth_gives_the_same_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux's reader returned the 100,000-deep object; the limit, not the platform, refuses it."""
    deep: Any = {}
    for _ in range(100_000):
        deep = [deep]
    monkeypatch.setattr(catalog_api.json, "loads", lambda _body: deep)

    assert dict(await _reply(b"{}")) == REFUSAL


@pytest.mark.asyncio
async def test_a_reader_that_runs_out_of_stack_gives_the_same_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def overflow(_body: bytes) -> object:
        raise RecursionError

    monkeypatch.setattr(catalog_api.json, "loads", overflow)

    assert dict(await _reply(b"{}")) == REFUSAL


def test_the_body_builder_agrees_with_the_counter() -> None:
    assert not exceeds_depth(json.loads(_body(MAX_REPLY_DEPTH, "objects")))
