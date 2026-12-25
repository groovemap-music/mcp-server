"""Free-text values sent through real HTTP routing built from the promoted contract.

The producer's `/api/node/{node_id}` and `/api/lookup/{provider}/{value}` take a genre or style
name, or a catalogue identifier, as a route segment. These tests serve those exact contract
templates with Starlette's router (the same routing catalog-api runs on), call the MCP tools
through a real httpx client, and check what the route actually received. A value the route can
carry must arrive intact; a value it cannot carry must be refused with an error that says so,
never answered with the 404 a real miss gets.

When the contract promotes a slash-carrying route (gm-catalog-api-nhs4, then
gm-mcp-server-doj5 here), `test_slash_handling_follows_what_the_contract_route_can_carry`
fails until the tools send the slash and return the producer's answer.
"""

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request  # noqa: TC002 -- runtime annotation for route handlers
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_server.server import AppContext, get_genre_details, get_style_details, lookup_release


ROOT = Path(__file__).resolve().parents[1]
OPERATIONS = json.loads((ROOT / "contracts/catalog-api/mcp-server/v1/routes.json").read_text())["operations"]


def _producer() -> tuple[Starlette, list[str]]:
    """Serve the contracted node and lookup templates, echoing what the route received."""
    received: list[str] = []

    async def node(request: Request) -> JSONResponse:
        received.append(request.url.path)
        return JSONResponse({"name": request.path_params["node_id"], "type": request.query_params.get("type")})

    async def lookup(request: Request) -> JSONResponse:
        received.append(request.url.path)
        return JSONResponse({"provider": request.path_params["provider"], "value": request.path_params["value"], "releases": []})

    async def anywhere_else(request: Request) -> JSONResponse:
        received.append(request.url.path)
        return JSONResponse({"detail": "Not Found"}, status_code=404)

    routes = [
        Route(OPERATIONS["node"]["path"], node),
        Route(OPERATIONS["lookup"]["path"], lookup),
        # Records a request that a dropped or climbed segment sent to some other route.
        Route("/{rest:path}", anywhere_else),
    ]
    return Starlette(routes=routes), received


def _context(app: Starlette) -> Any:
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    ctx = MagicMock()
    ctx.request_context.lifespan_context = AppContext(client=client, base_url="http://catalog-api")
    return ctx


async def _call(tool: str, value: str, ctx: Any) -> dict[str, Any]:
    if tool == "lookup_release":
        return await lookup_release(ctx=ctx, provider="catalog_number", value=value)
    if tool == "get_genre_details":
        return await get_genre_details(ctx=ctx, genre_name=value)
    return await get_style_details(ctx=ctx, style_name=value)


def _answer(tool: str, value: str) -> dict[str, Any]:
    if tool == "lookup_release":
        return {"provider": "catalog_number", "value": value, "releases": []}
    return {"name": value, "type": "genre" if tool == "get_genre_details" else "style"}


TOOLS = ["get_genre_details", "get_style_details", "lookup_release"]
ARGUMENT = {"get_genre_details": "genre_name", "get_style_details": "style_name", "lookup_release": "value"}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("value", ["Funk Soul", "ABC 123-45", "R&B", "50%", "a\\b", "#1?", "Vol. 1", "...", ".5"])
async def test_a_value_the_route_can_carry_arrives_intact(tool: str, value: str) -> None:
    app, received = _producer()

    result = await _call(tool, value, _context(app))

    assert result == _answer(tool, value)
    assert len(received) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
@pytest.mark.parametrize("value", ["", "   ", ".", "..", " . "])
async def test_an_empty_or_dot_segment_value_is_refused_and_nothing_is_sent(tool: str, value: str) -> None:
    """An empty segment or a dot-segment names nothing and would reach another route: refuse it.

    Unrefused, `..` went out as `GET /api?type=genre` (or `/api/lookup`), `.` as `/api/node`,
    and an empty value as `/api/node/` (gm-mcp-server-gkr).
    """
    app, received = _producer()

    result = await _call(tool, value, _context(app))

    assert result["error"].startswith(f"Invalid {ARGUMENT[tool]}: ")
    assert "no request was sent" in result["detail"]
    assert received == []


@pytest.mark.asyncio
async def test_unrefused_dot_segments_leave_the_contracted_route() -> None:
    """Why the refusal exists: built into the path, these values reach some other route."""
    app, received = _producer()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://catalog-api") as client:
        await client.get("/api/node/..", params={"type": "genre"})
        await client.get("/api/node/.", params={"type": "genre"})
        await client.get("/api/node/", params={"type": "genre"})
        await client.get("/api/lookup/barcode/..")

    assert received == ["/api", "/api/node", "/api/node/", "/api/lookup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", TOOLS)
async def test_slash_handling_follows_what_the_contract_route_can_carry(tool: str) -> None:
    """Right answer when the contracted route carries a slash; an explicit refusal when it cannot."""
    app, received = _producer()
    value = "Funk / Soul" if tool != "lookup_release" else "ABC 123/45"
    probe = "/api/node/a%2Fb?type=genre" if tool != "lookup_release" else "/api/lookup/catalog_number/a%2Fb"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://catalog-api") as client:
        route_carries_slash = (await client.get(probe)).status_code == 200
    received.clear()

    result = await _call(tool, value, _context(app))

    if route_carries_slash:
        assert result == _answer(tool, value)
    else:
        assert result["error"].startswith("Unsupported ")
        assert "cannot be looked up yet" in result["error"]
        assert "not a 'not found' answer" in result["detail"]
        assert "404" not in json.dumps(result)
        assert received == []


@pytest.mark.asyncio
async def test_the_contracted_segment_drops_a_slash_today() -> None:
    """Why the refusal exists: the promoted plain segment answers 404 to an encoded slash.

    This fails once the contract promotes a slash-carrying route; remove the refusal in
    `tool_routing._path_segment` then (gm-mcp-server-doj5).
    """
    app, _ = _producer()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://catalog-api") as client:
        assert (await client.get("/api/node/Funk%20%2F%20Soul", params={"type": "genre"})).status_code == 404
        assert (await client.get("/api/lookup/catalog_number/ABC%20123%2F45")).status_code == 404
