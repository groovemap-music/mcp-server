"""nlq_query against Catalog API's signed-in-user, daily-capped contract."""

import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from mcp.client import Client

from mcp_server.catalog_api import AppContext
from mcp_server.registration import GrooveMapServer, register_tools


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable


BASE_URL = "http://catalog-api.internal:8004"


def _server(handler: Callable[[httpx.Request], httpx.Response], **tokens: str | None) -> GrooveMapServer:
    @asynccontextmanager
    async def lifespan(_server: GrooveMapServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=30.0) as client:
            yield AppContext(client=client, base_url=BASE_URL, **tokens)

    server = GrooveMapServer("nlq-auth", lifespan=lifespan)
    register_tools(server)
    return server


async def _ask(handler: Callable[[httpx.Request], httpx.Response], **tokens: str | None) -> tuple[bool | None, dict[str, Any]]:
    async with Client(_server(handler, **tokens)) as client:
        result = await client.call_tool("nlq_query", {"query": "who recorded for Factory Records?"})
    return result.is_error, json.loads(result.content[0].text)  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_an_uncached_question_carries_the_scoped_app_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # Fake of the catalog-api contract: a scoped app token runs uncached questions.
        seen.append(request)
        if request.headers.get("authorization") != "Bearer dscg_scoped":
            return httpx.Response(401, json={"error": "Log in to ask a new question"})
        return httpx.Response(200, json={"summary": "Joy Division", "cached": False})

    is_error, payload = await _ask(handler, app_token="dscg_scoped")

    assert not is_error
    assert payload["summary"] == "Joy Division"
    assert [r.headers["authorization"] for r in seen] == ["Bearer dscg_scoped"]


@pytest.mark.asyncio
async def test_no_user_token_sends_no_credential_so_cached_answers_still_work() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"summary": "cached", "cached": True})

    is_error, payload = await _ask(handler)

    assert not is_error
    assert payload["cached"] is True
    assert "authorization" not in seen[0].headers


@pytest.mark.asyncio
async def test_the_token_is_not_sent_to_other_catalog_routes() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async with Client(_server(handler, app_token="dscg_scoped")) as client:
        await client.call_tool("get_graph_stats", {})

    assert "authorization" not in seen[0].headers


@pytest.mark.asyncio
async def test_a_401_is_a_named_sign_in_error() -> None:
    is_error, payload = await _ask(lambda _r: httpx.Response(401, json={"error": "Log in to ask a new question"}))

    assert is_error is True
    assert payload["error"].startswith("sign-in required")
    assert "no GROOVEMAP_CATALOG_APP_TOKEN is configured" in payload["error"]
    assert "GROOVEMAP_CATALOG_APP_TOKEN" in payload["detail"]
    assert payload["status"] == 401


@pytest.mark.asyncio
async def test_a_refused_token_with_a_cached_answer_retries_once_without_it() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "authorization" in request.headers:
            return httpx.Response(401, json={"error": "invalid token"})
        return httpx.Response(200, json={"summary": "cached", "cached": True})

    is_error, payload = await _ask(handler, app_token="dscg_delegated_only")

    assert not is_error
    assert payload["cached"] is True
    assert len(seen) == 2
    assert seen[0].headers["authorization"] == "Bearer dscg_delegated_only"
    assert "authorization" not in seen[1].headers


@pytest.mark.asyncio
async def test_a_refused_token_with_an_uncached_question_names_the_refused_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(401, json={"error": "nope"})

    is_error, payload = await _ask(handler, app_token="dscg_delegated_only")

    assert is_error is True
    assert payload["error"].startswith("sign-in required")
    assert "configured GROOVEMAP_CATALOG_APP_TOKEN" in payload["error"]
    assert "revoked or without the nlq:query scope" in payload["error"]
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_an_accepted_token_sends_one_request() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"summary": "ok"})

    await _ask(handler, app_token="dscg_scoped")

    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 503])
async def test_only_a_401_is_retried(status: int) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"error": "x"})

    await _ask(handler, app_token="dscg_scoped")

    assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    ["You have asked today's allowance of new questions; try again tomorrow", "The daily question budget is spent; try again tomorrow"],
)
async def test_a_429_is_a_named_daily_limit_error_with_the_reset(message: str) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": message}, headers={"Retry-After": "3600"})

    is_error, payload = await _ask(handler, app_token="dscg_scoped")

    assert is_error is True
    assert payload["error"] == f"daily question limit reached: {message}"
    assert payload["retry_after_seconds"] == 3600
    assert payload["status"] == 429


@pytest.mark.asyncio
async def test_a_per_minute_429_has_its_own_name() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "Rate limit exceeded: 10 per 1 minute"}, headers={"Retry-After": "30"})

    is_error, payload = await _ask(handler, app_token="dscg_scoped")

    assert is_error is True
    assert payload["error"] == "too many questions in a short time, try again shortly: Rate limit exceeded: 10 per 1 minute"
    assert "daily" not in payload["error"]
    assert payload["retry_after_seconds"] == 30


@pytest.mark.asyncio
async def test_an_unrecognised_429_does_not_claim_to_be_the_daily_limit() -> None:
    is_error, payload = await _ask(lambda _r: httpx.Response(429, json={"error": "slow down"}), app_token="dscg_scoped")

    assert is_error is True
    assert payload["error"] == "API returned HTTP 429: slow down"
    assert "daily" not in payload["error"]


@pytest.mark.asyncio
async def test_other_statuses_keep_the_generic_mapping() -> None:
    is_error, payload = await _ask(lambda _r: httpx.Response(503, json={"error": "NLQ is not available"}))

    assert is_error is True
    assert payload["error"] == "API returned HTTP 503"


@pytest.mark.asyncio
async def test_a_question_over_the_apis_limit_is_refused_before_any_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    async with Client(_server(handler, app_token="dscg_scoped")) as client:
        result = await client.call_tool("nlq_query", {"query": "q" * 501})

    assert result.is_error is True
