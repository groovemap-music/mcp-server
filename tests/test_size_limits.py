"""Size limits on what a tool sends to the Catalog API and on what it brings back.

Before these limits a 20 MB `/api/genre-tree` reply was read whole and delivered to the MCP
client as one 42 MB JSON-RPC line (the payload twice: as `content` text and again as
`structuredContent`), a 1,000,000-character `nlq_query` question was forwarded whole, and a
50,000-character style name became a 50 KB request path. These tests run those scenarios.
"""

from __future__ import annotations

import gzip
import inspect
import json
import types
import typing
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest
from mcp import Client

from mcp_server.catalog_api import MAX_RESPONSE_BYTES, AppContext
from mcp_server.registration import GrooveMapServer, register_tools
from mcp_server.server import get_artist_details, get_genre_tree, get_style_details, nlq_query, search
from mcp_server.tool_routing import TOOL_HANDLERS


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from mcp.server import MCPServer


def _context(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[Any, list[httpx.Request]]:
    """An MCP context whose Catalog API is a real httpx client over `handler`, recording requests."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    ctx = MagicMock()
    ctx.request_context.lifespan_context = AppContext(client=client, base_url="http://catalog-api")
    return ctx, seen


def _huge_tree(size: int) -> dict[str, Any]:
    """A genre tree whose JSON encoding is at least `size` bytes."""
    style = {"name": "S" * 40, "release_count": 1}
    return {"genres": [{"name": "Electronic", "styles": [style] * (size // len(json.dumps(style)) + 1)}]}


class TestResponseLimit:
    @pytest.mark.asyncio
    async def test_a_20_mb_genre_tree_is_refused_with_the_limit_named(self) -> None:
        body = json.dumps(_huge_tree(20 * 1024 * 1024)).encode()
        ctx, _ = _context(lambda _request: httpx.Response(200, content=body, headers={"content-type": "application/json"}))

        result = await get_genre_tree(ctx=ctx)

        assert set(result) == {"error", "detail", "route"}
        assert result["error"] == f"API response exceeded the {MAX_RESPONSE_BYTES:,}-byte limit"
        assert "genres" not in result

    @pytest.mark.asyncio
    async def test_a_reply_with_no_length_stops_being_read_at_the_limit(self) -> None:
        """No Content-Length to refuse on: the stream itself is cut off, not read to the end."""
        chunk = b" " * 65_536
        pulled = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal pulled
            yield b'{"genres": ['
            while True:  # an endless reply: only a reader that stops can finish this test
                pulled += 1
                yield chunk

        ctx, _ = _context(lambda _request: httpx.Response(200, content=chunks()))

        result = await get_genre_tree(ctx=ctx)

        assert result["error"] == f"API response exceeded the {MAX_RESPONSE_BYTES:,}-byte limit"
        assert pulled * len(chunk) <= MAX_RESPONSE_BYTES + len(chunk)

    @pytest.mark.asyncio
    async def test_the_limit_counts_decoded_bytes_so_a_compressed_reply_cannot_slip_past(self) -> None:
        raw = json.dumps(_huge_tree(4 * MAX_RESPONSE_BYTES)).encode()
        packed = gzip.compress(raw)
        assert len(packed) < MAX_RESPONSE_BYTES < len(raw)
        ctx, _ = _context(lambda _request: httpx.Response(200, content=packed, headers={"content-encoding": "gzip"}))

        result = await get_genre_tree(ctx=ctx)

        assert result["error"] == f"API response exceeded the {MAX_RESPONSE_BYTES:,}-byte limit"

    @pytest.mark.asyncio
    async def test_a_reply_at_the_limit_is_returned_whole(self) -> None:
        reply = {"pad": "x" * (MAX_RESPONSE_BYTES - len(json.dumps({"pad": ""})))}
        body = json.dumps(reply).encode()
        assert len(body) == MAX_RESPONSE_BYTES
        ctx, _ = _context(lambda _request: httpx.Response(200, content=body))

        assert await get_genre_tree(ctx=ctx) == reply


class TestArgumentCaps:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("call", "error"),
        [
            (lambda ctx: nlq_query(ctx=ctx, query="q" * 1_000_000), "query is too long: 1,000,000 characters; nlq_query accepts at most 500"),
            (
                lambda ctx: get_style_details(ctx=ctx, style_name="s" * 50_000),
                "style_name is too long: 50,000 characters; get_style_details accepts at most 500",
            ),
            (
                lambda ctx: get_artist_details(ctx=ctx, artist_id="1" * 5_000),
                "artist_id is too long: 5,000 characters; get_artist_details accepts at most 19",
            ),
            (lambda ctx: search(ctx=ctx, query="m" * 501), "query is too long: 501 characters; search accepts at most 500"),
            (lambda ctx: search(ctx=ctx, query="miles", country=["Japan"] * 65), "country has too many entries: 65; search accepts at most 64"),
            (
                lambda ctx: search(ctx=ctx, query="miles", country=["Japan", "J" * 101]),
                "country has an entry that is too long: 101 characters; search accepts at most 100 per entry",
            ),
        ],
    )
    async def test_an_oversized_argument_is_refused_before_any_request(self, call: Any, error: str) -> None:
        ctx, seen = _context(lambda _request: httpx.Response(200, json={}))

        result = await call(ctx)

        assert result == {"error": error, "detail": "No request was sent to the Catalog API."}
        assert seen == []

    @pytest.mark.asyncio
    async def test_values_at_their_cap_are_sent_unchanged(self) -> None:
        ctx, seen = _context(lambda _request: httpx.Response(200, json={"answer": "ok"}))

        assert await nlq_query(ctx=ctx, query="q" * 500) == {"answer": "ok"}
        assert await get_style_details(ctx=ctx, style_name="s" * 500) == {"answer": "ok"}
        assert await get_artist_details(ctx=ctx, artist_id="1" * 19) == {"answer": "ok"}

        assert json.loads(seen[0].content) == {"query": "q" * 500}
        assert seen[1].url.path == "/api/node/" + "s" * 500
        assert seen[2].url.path == "/api/node/" + "1" * 19

    def test_every_free_form_string_argument_has_a_cap(self) -> None:
        """A new tool, or a new string parameter, cannot reach the Catalog API unbounded."""

        def is_capped_kind(annotation: Any) -> bool:
            if annotation is str:
                return True
            origin = typing.get_origin(annotation)
            if origin in (types.UnionType, typing.Union):
                return any(is_capped_kind(arg) for arg in typing.get_args(annotation))
            return origin is list and typing.get_args(annotation) == (str,)

        uncapped = []
        for handler in TOOL_HANDLERS:
            caps = getattr(handler, "__argument_caps__", {})
            hints = typing.get_type_hints(inspect.unwrap(handler))
            uncapped += [
                f"{handler.__name__}.{name}" for name in inspect.signature(handler).parameters if is_capped_kind(hints.get(name)) and name not in caps
            ]
        assert uncapped == []


def _server(handler: Callable[[httpx.Request], httpx.Response]) -> MCPServer:
    """The registered tool set over a Catalog API answered by `handler`, as a client would meet it."""

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield AppContext(client=client, base_url="http://catalog-api")

    server = GrooveMapServer("size-limits", lifespan=lifespan)
    register_tools(server)
    return server


class TestResultSentOnce:
    @pytest.mark.asyncio
    async def test_a_tool_result_is_sent_once_as_text(self) -> None:
        tree = {"genres": [{"name": "Electronic", "styles": [{"name": "Techno", "release_count": 3}]}]}
        async with Client(_server(lambda _request: httpx.Response(200, json=tree))) as client:
            result = await client.call_tool("get_genre_tree", {})

        assert result.structured_content is None
        assert len(result.content) == 1
        assert json.loads(result.content[0].text) == tree

    @pytest.mark.asyncio
    async def test_no_tool_advertises_an_output_schema(self) -> None:
        async with Client(_server(lambda _request: httpx.Response(200, json={}))) as client:
            listed = await client.list_tools()

        assert {tool.name: tool.output_schema for tool in listed.tools} == {handler.__name__: None for handler in TOOL_HANDLERS}

    @pytest.mark.asyncio
    async def test_the_20_mb_scenario_end_to_end_is_a_short_error(self) -> None:
        body = json.dumps(_huge_tree(20 * 1024 * 1024)).encode()
        async with Client(_server(lambda _request: httpx.Response(200, content=body))) as client:
            result = await client.call_tool("get_genre_tree", {})

        assert result.structured_content is None
        text = result.content[0].text
        assert result.is_error is True
        assert len(text) < 1_000
        assert json.loads(text)["error"] == f"API response exceeded the {MAX_RESPONSE_BYTES:,}-byte limit"


class TestMaxResultBytesSetting:
    """GROOVEMAP_MCP_MAX_RESULT_BYTES: a whole number of bytes from 1,024 up, else the default."""

    def test_unset_or_blank_is_the_default(self) -> None:
        from mcp_server.catalog_api import DEFAULT_MAX_RESULT_BYTES, max_result_bytes_choice

        assert max_result_bytes_choice(None) == max_result_bytes_choice("  ") == DEFAULT_MAX_RESULT_BYTES == 262_144

    def test_a_number_is_used(self) -> None:
        from mcp_server.catalog_api import max_result_bytes_choice

        assert max_result_bytes_choice(" 2048 ") == 2048

    @pytest.mark.parametrize("raw", ["1023", "-5", "12k", "0x400", "1.5"])
    def test_anything_else_is_refused_without_echoing_it(self, raw: str) -> None:
        from mcp_server.catalog_api import SettingError, max_result_bytes_choice

        with pytest.raises(SettingError, match="GROOVEMAP_MCP_MAX_RESULT_BYTES must be") as info:
            max_result_bytes_choice(raw)
        assert raw not in str(info.value)
