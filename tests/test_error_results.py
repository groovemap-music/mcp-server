"""Failures reach the MCP client as error results that say what went wrong.

Before this, every failure went out as an ordinary result (`isError` false), a 4xx reply was
reduced to `API returned HTTP <status>` with the producer's reason dropped, a timeout read
`API request failed: ` with nothing after it, an HTML reply surfaced as a JSON decoder message,
and every error echoed the configured base URL, credentials included. These tests replay those
scenarios through a real MCP client over a Catalog API answered by `httpx.MockTransport`.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from mcp import Client

from mcp_server.catalog_api import MAX_ERROR_BODY_BYTES, MAX_REASON_CHARS, AppContext
from mcp_server.registration import GrooveMapServer, register_tools


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from mcp.server import MCPServer
    from mcp.types import CallToolResult


BASE_URL = "http://catalog-user:hunter2@catalog-api.internal:8004"


def _server(handler: Callable[[httpx.Request], httpx.Response], *, app_token: str | None = None) -> MCPServer:
    """The registered tool set over a Catalog API answered by `handler`, with the production timeout."""

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0) as client:
            yield AppContext(client=client, base_url=BASE_URL, app_token=app_token)

    server = GrooveMapServer("error-results", lifespan=lifespan)
    register_tools(server)
    return server


async def _call(handler: Callable[[httpx.Request], httpx.Response], tool: str, arguments: dict[str, Any], **kwargs: Any) -> CallToolResult:
    async with Client(_server(handler, **kwargs)) as client:
        return await client.call_tool(tool, arguments)


def _payload(result: CallToolResult) -> dict[str, Any]:
    assert len(result.content) == 1
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


def _raise(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        exc.request = request  # type: ignore[attr-defined]
        raise exc

    return handler


def _never_called(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"no request expected, got {request.url}")


class TestProducerRefusals:
    @pytest.mark.asyncio
    async def test_a_two_character_search_is_an_error_naming_the_producers_reason(self) -> None:
        detail = [{"type": "string_too_short", "loc": ["query", "q"], "msg": "String should have at least 3 characters", "input": "U2"}]
        result = await _call(lambda _request: httpx.Response(422, json={"detail": detail}), "search", {"query": "U2"})

        assert result.is_error is True
        assert _payload(result) == {
            "error": "API returned HTTP 422: q: String should have at least 3 characters",
            "status": 422,
            "route": "/api/search",
        }

    @pytest.mark.asyncio
    async def test_a_missing_artist_carries_the_producers_error_text(self) -> None:
        result = await _call(lambda _request: httpx.Response(404, json={"error": "Artist not found"}), "get_artist_details", {"artist_id": "999"})

        assert result.is_error is True
        assert _payload(result) == {"error": "API returned HTTP 404: Artist not found", "status": 404, "route": "/api/node/999"}

    @pytest.mark.asyncio
    async def test_a_lookup_miss_returns_the_producers_no_release_found_error(self) -> None:
        """docs/tools.md promises the producer's "no release found" error is what comes back."""
        body = {"error": "No release found for barcode '000'"}
        result = await _call(lambda _request: httpx.Response(404, json=body), "lookup_release", {"provider": "barcode", "value": "000"})

        assert result.is_error is True
        assert _payload(result)["error"] == "API returned HTTP 404: No release found for barcode '000'"

    @pytest.mark.asyncio
    async def test_a_string_detail_is_used_when_there_is_no_error_field(self) -> None:
        body = {"detail": "Not authenticated"}
        result = await _call(lambda _request: httpx.Response(401, json=body), "get_consent", {}, app_token="app-token-value")

        assert result.is_error is True
        assert _payload(result)["error"] == "API returned HTTP 401: Not authenticated"

    @pytest.mark.asyncio
    async def test_the_producers_reason_is_length_capped(self) -> None:
        result = await _call(lambda _request: httpx.Response(400, json={"error": "x" * 10_000}), "get_graph_stats", {})

        error = _payload(result)["error"]
        assert error == f"API returned HTTP 400: {'x' * (MAX_REASON_CHARS - 1)}…"

    @pytest.mark.asyncio
    async def test_a_4xx_without_a_json_reason_reports_the_status(self) -> None:
        result = await _call(lambda _request: httpx.Response(404, text="<html>Not Found</html>"), "get_graph_stats", {})

        assert result.is_error is True
        assert _payload(result) == {"error": "API returned HTTP 404", "status": 404, "route": "/api/graph/stats"}

    @pytest.mark.asyncio
    async def test_an_oversized_4xx_body_is_not_read_for_a_reason(self) -> None:
        body = json.dumps({"error": "too big to read", "padding": " " * MAX_ERROR_BODY_BYTES}).encode()
        result = await _call(lambda _request: httpx.Response(400, content=body), "get_graph_stats", {})

        assert _payload(result)["error"] == "API returned HTTP 400"

    @pytest.mark.asyncio
    async def test_a_5xx_body_stays_on_the_server(self) -> None:
        """A 5xx body describes the producer's internals, not the caller's request."""
        body = {"detail": "neo4j auth failed for bolt://neo4j:secret@graph:7687"}
        result = await _call(lambda _request: httpx.Response(500, json=body), "get_graph_stats", {})

        assert result.is_error is True
        assert _payload(result) == {"error": "API returned HTTP 500", "status": 500, "route": "/api/graph/stats"}


class TestTransportFailures:
    @pytest.mark.parametrize(
        ("exc", "cause"),
        [
            (httpx.ReadTimeout(""), "the Catalog API sent no reply within 30 seconds"),
            (httpx.ConnectTimeout(""), "could not connect to the Catalog API within 30 seconds"),
            (httpx.WriteTimeout(""), "the request could not be sent to the Catalog API within 30 seconds"),
            (httpx.PoolTimeout(""), "no connection to the Catalog API became free within 30 seconds"),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_timeout_names_a_plain_cause(self, exc: httpx.TimeoutException, cause: str) -> None:
        result = await _call(_raise(exc), "get_graph_stats", {})

        assert result.is_error is True
        assert _payload(result) == {"error": f"API request timed out: {cause}", "route": "/api/graph/stats"}

    @pytest.mark.asyncio
    async def test_an_html_reply_from_a_gateway_is_named_as_not_json(self) -> None:
        page = "<html><body>Bad gateway, try later</body></html>"
        result = await _call(
            lambda _request: httpx.Response(200, text=page, headers={"content-type": "text/html; charset=utf-8"}), "get_graph_stats", {}
        )

        assert result.is_error is True
        assert _payload(result) == {"error": "API returned a reply that is not JSON (text/html)", "route": "/api/graph/stats"}

    @pytest.mark.asyncio
    async def test_a_refused_connection_keeps_its_reason(self) -> None:
        result = await _call(_raise(httpx.ConnectError("All connection attempts failed")), "get_graph_stats", {})

        assert result.is_error is True
        assert _payload(result) == {"error": "API request failed: All connection attempts failed", "route": "/api/graph/stats"}

    @pytest.mark.asyncio
    async def test_an_exception_quoting_the_request_url_has_the_base_url_masked(self) -> None:
        result = await _call(_raise(httpx.ConnectError(f"cannot reach {BASE_URL}/api/graph/stats")), "get_graph_stats", {})

        assert _payload(result)["error"] == "API request failed: cannot reach <API_BASE_URL>/api/graph/stats"


class TestNoBaseUrlInResults:
    @pytest.mark.parametrize(
        "handler",
        [
            lambda _request: httpx.Response(404, json={"error": "Artist not found"}),
            lambda _request: httpx.Response(500, json={}),
            lambda _request: httpx.Response(200, text="<html></html>"),
            _raise(httpx.ConnectError("All connection attempts failed")),
            _raise(httpx.ReadTimeout("")),
        ],
        ids=["404", "500", "not-json", "connect-error", "timeout"],
    )
    @pytest.mark.asyncio
    async def test_no_failure_reports_the_configured_base_url_or_its_credentials(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        result = await _call(handler, "get_graph_stats", {})

        text = result.content[0].text  # type: ignore[union-attr]
        assert result.is_error is True
        assert "hunter2" not in text
        assert "catalog-api.internal" not in text
        assert "url" not in _payload(result)
        assert _payload(result)["route"] == "/api/graph/stats"


class TestEveryRefusalIsAnError:
    @pytest.mark.parametrize(
        ("tool", "arguments", "expected"),
        [
            ("search", {"query": "Kraftwerk", "types": "song"}, "Invalid types: has unknown type(s) song"),
            ("search", {"query": "x" * 501}, "query is too long"),
            ("get_artist_details", {"artist_id": "abc"}, "Invalid artist_id"),
            ("get_genre_details", {"genre_name": "Funk / Soul"}, "Unsupported genre_name"),
            ("find_path", {"from_name": "A", "from_type": "song", "to_name": "B", "to_type": "artist"}, "Invalid from_type"),
            ("get_consent", {}, "delegation not configured"),
            ("set_consent", {"purpose": "nope", "granted": True}, "Invalid purpose"),
        ],
    )
    @pytest.mark.asyncio
    async def test_an_argument_or_configuration_refusal_is_an_error_result(self, tool: str, arguments: dict[str, Any], expected: str) -> None:
        result = await _call(_never_called, tool, arguments)

        assert result.is_error is True
        assert expected in _payload(result)["error"]

    @pytest.mark.asyncio
    async def test_no_path_is_an_answer_not_an_error_result(self) -> None:
        result = await _call(
            lambda _request: httpx.Response(200, json={"found": False, "length": None, "path": []}),
            "find_path",
            {"from_name": "A", "from_type": "artist", "to_name": "B", "to_type": "artist"},
        )

        assert result.is_error is False
        assert _payload(result)["found"] is False
        assert "larger max_depth" in _payload(result)["reason"]

    @pytest.mark.asyncio
    async def test_a_null_path_reply_is_an_unexpected_reply_not_no_path(self) -> None:
        result = await _call(
            lambda _request: httpx.Response(200, content=b"null"),
            "find_path",
            {"from_name": "A", "from_type": "artist", "to_name": "B", "to_type": "artist"},
        )

        assert result.is_error is True
        assert "JSON null where an object was expected" in _payload(result)["error"]

    @pytest.mark.asyncio
    async def test_a_success_is_not_an_error_result(self) -> None:
        stats = {"artists": 3, "labels": 2}
        result = await _call(lambda _request: httpx.Response(200, json=stats), "get_graph_stats", {})

        assert result.is_error is False
        assert _payload(result) == stats


class TestProducerReasonParsing:
    @pytest.mark.parametrize(
        ("body", "reason"),
        [
            (b'{"error": "Artist not found", "detail": "ignored"}', "Artist not found"),
            (b'{"error": "  ", "detail": "Not authenticated"}', "Not authenticated"),
            (b'{"detail": [{"loc": ["body", "granted"], "msg": "Input should be a valid boolean"}]}', "granted: Input should be a valid boolean"),
            (b'{"detail": [{"msg": "no location"}, "plain entry", {"loc": []}]}', "no location; plain entry"),
            (b'{"detail": {"code": 7}}', None),
            (b'{"message": "not a field we read"}', None),
            (b'["a", "list"]', None),
            (b"not json", None),
        ],
    )
    def test_the_reason_is_read_from_error_then_detail(self, body: bytes, reason: str | None) -> None:
        from mcp_server.catalog_api import _producer_reason

        assert _producer_reason(body) == reason

    def test_a_timeout_of_an_unknown_kind_still_has_a_cause(self) -> None:
        from unittest.mock import MagicMock

        from mcp_server.catalog_api import _timeout_cause

        app = AppContext(client=MagicMock(spec=httpx.AsyncClient), base_url=BASE_URL)

        assert _timeout_cause(app, httpx.TimeoutException("")) == "the Catalog API did not answer in time"
        assert _timeout_cause(app, httpx.ReadTimeout("")) == "the Catalog API sent no reply"


class TestRepliesThatAreNotObjects:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("body", "kind", "preview"),
        [("[1, 2, 3]", "list", "[1, 2, 3]"), ('"oops"', "str", '"oops"'), ("null", "null", "null")],
    )
    @pytest.mark.parametrize(("tool", "arguments", "route"), [("get_graph_stats", {}, "/api/graph/stats"), ("get_genre_tree", {}, "/api/genre-tree")])
    async def test_the_error_names_the_route_and_what_came_back(
        self, tool: str, arguments: dict[str, Any], route: str, body: str, kind: str, preview: str
    ) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body, headers={"content-type": "application/json"})

        result = await _call(handler, tool, arguments)

        assert result.is_error is True
        assert _payload(result) == {"error": f"API returned a JSON {kind} where an object was expected: {preview}", "route": route}

    @pytest.mark.asyncio
    async def test_a_long_reply_is_truncated_and_never_quotes_credentials(self) -> None:
        body = json.dumps([f"{BASE_URL}/x", "y" * 500])
        result = await _call(lambda _request: httpx.Response(200, content=body), "get_graph_stats", {})

        text = _payload(result)["error"]
        assert result.is_error is True
        assert "hunter2" not in text
        assert len(text) < 200
        assert text.endswith("…")


def test_narrowing_advice_names_the_arguments_of_that_tool_or_says_it_has_none() -> None:
    from mcp_server.registration import narrowing_advice
    from mcp_server.tool_routing import find_path, get_genre_tree, search

    assert narrowing_advice(search) == "Narrow the request with types, media, country, limit."
    assert narrowing_advice(find_path) == "Narrow the request with max_depth."
    assert narrowing_advice(get_genre_tree).startswith("get_genre_tree has no argument that narrows its answer")
