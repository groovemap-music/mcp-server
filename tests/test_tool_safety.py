"""The tools say which of them write, and the writes cannot happen behind the collector's back.

Before this, `tools/list` carried `annotations=None` on all sixteen tools, so no client could
tell a read from a write. With a delegated token, `set_consent(purpose="model_training",
granted=true)` sent `PUT /api/user/consent/model_training` on the first call with no
confirmation step, so text planted in the catalog could talk the assistant into a grant;
`record_recommendation_outcome` posted an event with empty ids; and with no token all three
delegated tools were still advertised to every client. These tests replay those scenarios
through a real MCP client, in process and over stdio.
"""

from __future__ import annotations

import json
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.types import ElicitResult

from mcp_server.catalog_api import AppContext
from mcp_server.registration import GrooveMapServer, register_tools
from mcp_server.server import app_lifespan, mcp
from mcp_server.tool_routing import CATALOG_HANDLERS, DELEGATED_HANDLERS


if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from mcp.server import MCPServer
    from mcp.types import CallToolResult


CATALOG_TOOLS = {handler.__name__ for handler in CATALOG_HANDLERS}
DELEGATED_TOOLS = {"record_recommendation_outcome", "get_consent", "set_consent"}
# The in-process client negotiates the current protocol (consent questions ride an
# `InputRequiredResult`); "legacy" forces the pre-2026 handshake (a mid-call
# `elicitation/create` request). The grant confirmation has to hold on both.
PROTOCOL_MODES = ["auto", "legacy"]


class _CatalogApi:
    """A Catalog API that records every request it receives and accepts each one."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"changed": True, "recorded": True})


def _server(api: _CatalogApi, *, delegated: bool = True) -> MCPServer:
    app_token = "app-token-value" if delegated else None

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            yield AppContext(client=client, base_url="http://catalog-api.internal:8004", app_token=app_token)

    server = GrooveMapServer("tool-safety", lifespan=lifespan)
    register_tools(server)
    return server


def _payload(result: CallToolResult) -> dict[str, Any]:
    return json.loads(result.content[0].text)  # type: ignore[union-attr]


def _answering(action: str, content: dict[str, Any] | None = None) -> Any:
    """An elicitation callback that records each question and gives the same answer to all."""
    questions: list[str] = []

    async def callback(_context: Any, params: Any) -> ElicitResult:
        questions.append(params.message)
        return ElicitResult(action=action, content=content)  # type: ignore[arg-type]

    callback.questions = questions  # type: ignore[attr-defined]
    return callback


class TestAnnotations:
    @pytest.mark.asyncio
    async def test_every_catalog_tool_and_get_consent_is_marked_read_only(self) -> None:
        tools = {tool.name: tool for tool in await mcp.list_tools()}

        for name in [*(CATALOG_TOOLS - {"nlq_query"}), "get_consent"]:
            annotations = tools[name].annotations
            assert annotations is not None, name
            assert annotations.read_only_hint is True, name
            assert annotations.open_world_hint is False, name

    @pytest.mark.asyncio
    async def test_set_consent_is_marked_as_an_idempotent_overwriting_write(self) -> None:
        annotations = {tool.name: tool for tool in await mcp.list_tools()}["set_consent"].annotations

        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is True
        assert annotations.idempotent_hint is True

    @pytest.mark.asyncio
    async def test_record_recommendation_outcome_is_marked_as_an_additive_repeatable_write(self) -> None:
        annotations = {tool.name: tool for tool in await mcp.list_tools()}["record_recommendation_outcome"].annotations

        assert annotations is not None
        assert annotations.read_only_hint is False
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is False

    @pytest.mark.asyncio
    async def test_the_annotations_reach_the_client_on_the_wire(self) -> None:
        async with Client(_server(_CatalogApi())) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}

        assert {name for name, tool in tools.items() if tool.annotations and tool.annotations.read_only_hint} == (CATALOG_TOOLS - {"nlq_query"}) | {
            "get_consent"
        }
        assert {name for name, tool in tools.items() if tool.annotations and tool.annotations.read_only_hint is False} == {
            "nlq_query",
            "record_recommendation_outcome",
            "set_consent",
        }


class TestDelegatedToolsNeedAToken:
    @pytest.mark.asyncio
    async def test_without_a_token_only_the_catalog_tools_are_offered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GROOVEMAP_CATALOG_APP_TOKEN", raising=False)
        server = GrooveMapServer("no-token", lifespan=app_lifespan)
        register_tools(server)

        async with Client(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            result = await client.call_tool("set_consent", {"purpose": "model_training", "granted": True})

        assert names == CATALOG_TOOLS
        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_with_a_token_all_sixteen_tools_are_offered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GROOVEMAP_CATALOG_APP_TOKEN", "app-token-value")
        monkeypatch.setenv("GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS", "on")
        server = GrooveMapServer("token", lifespan=app_lifespan)
        register_tools(server)

        async with Client(server) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}

        assert names == CATALOG_TOOLS | DELEGATED_TOOLS

    @pytest.mark.asyncio
    async def test_the_stdio_server_without_a_token_lists_only_the_catalog_tools(self) -> None:
        """The scenario the finding ran: `tools/list` over stdio from the real entry point."""
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_server.server"],
            env={"API_BASE_URL": "http://127.0.0.1:9"},
        )
        async with Client(params) as client:
            tools = (await client.list_tools()).tools

        assert {tool.name for tool in tools} == CATALOG_TOOLS
        assert all(tool.annotations is not None and tool.annotations.read_only_hint is (tool.name != "nlq_query") for tool in tools)

    def test_withdrawing_twice_is_harmless(self) -> None:
        from mcp_server.registration import withdraw_delegated_tools

        server = _server(_CatalogApi())
        withdraw_delegated_tools(server)
        withdraw_delegated_tools(server)

    def test_the_delegated_handlers_are_the_three_that_use_the_token(self) -> None:
        assert {handler.__name__ for handler in DELEGATED_HANDLERS} == DELEGATED_TOOLS


class TestConsentGrantIsConfirmedByTheCollector:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", PROTOCOL_MODES)
    async def test_a_grant_is_sent_only_after_the_collector_accepts(self, mode: str) -> None:
        api = _CatalogApi()
        answer = _answering("accept", {"grant": True})

        async with Client(_server(api), mode=mode, elicitation_callback=answer) as client:  # type: ignore[arg-type]
            result = await client.call_tool("set_consent", {"purpose": "model_training", "granted": True})

        assert result.is_error is False
        assert len(answer.questions) == 1
        assert "model_training" in answer.questions[0]
        assert [(request.method, request.url.path, json.loads(request.content)) for request in api.requests] == [
            ("PUT", "/api/user/consent/model_training", {"granted": True})
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", PROTOCOL_MODES)
    @pytest.mark.parametrize(("action", "content"), [("decline", None), ("cancel", None), ("accept", {"grant": False})])
    async def test_a_grant_the_collector_does_not_accept_sends_nothing(self, mode: str, action: str, content: dict[str, Any] | None) -> None:
        api = _CatalogApi()

        async with Client(_server(api), mode=mode, elicitation_callback=_answering(action, content)) as client:  # type: ignore[arg-type]
            result = await client.call_tool("set_consent", {"purpose": "model_training", "granted": True})

        assert result.is_error is True
        assert _payload(result)["error"] == "consent not granted: the collector did not confirm it"
        assert api.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", PROTOCOL_MODES)
    async def test_a_client_that_cannot_ask_the_collector_grants_nothing(self, mode: str) -> None:
        api = _CatalogApi()

        async with Client(_server(api), mode=mode) as client:  # type: ignore[arg-type]
            result = await client.call_tool("set_consent", {"purpose": "model_training", "granted": True})

        assert result.is_error is True
        assert _payload(result)["error"] == "consent not granted: this client cannot ask the collector to confirm it"
        assert api.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", PROTOCOL_MODES)
    async def test_a_revocation_is_not_asked_about(self, mode: str) -> None:
        api = _CatalogApi()
        answer = _answering("decline")

        async with Client(_server(api), mode=mode, elicitation_callback=answer) as client:  # type: ignore[arg-type]
            result = await client.call_tool("set_consent", {"purpose": "model_training", "granted": False})

        assert result.is_error is False
        assert answer.questions == []
        assert [(request.method, json.loads(request.content)) for request in api.requests] == [("PUT", {"granted": False})]

    @pytest.mark.asyncio
    async def test_no_question_is_asked_for_a_call_that_will_be_refused(self) -> None:
        api = _CatalogApi()
        answer = _answering("accept", {"grant": True})

        async with Client(_server(api), elicitation_callback=answer) as client:
            unknown = await client.call_tool("set_consent", {"purpose": "marketing", "granted": True})
        async with Client(_server(api, delegated=False), elicitation_callback=answer) as client:
            undelegated = await client.call_tool("set_consent", {"purpose": "model_training", "granted": True})

        assert "Invalid purpose" in _payload(unknown)["error"]
        assert _payload(undelegated)["error"] == "delegation not configured"
        assert answer.questions == []
        assert api.requests == []

    @pytest.mark.asyncio
    async def test_a_direct_call_with_no_confirmation_grants_nothing(self) -> None:
        """A Python caller that bypasses the MCP server never reaches the grant either."""
        from unittest.mock import MagicMock

        from mcp_server.server import set_consent

        api = _CatalogApi()
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
            ctx = MagicMock()
            ctx.request_context.lifespan_context = AppContext(client=http, base_url="http://catalog-api.internal:8004", app_token="t")

            result = await set_consent(ctx=ctx, purpose="model_training", granted=True)

        assert result["error"] == "consent not granted: the collector did not confirm it"
        assert api.requests == []


class TestRecommendationOutcomeIds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("impression_id", "item_id", "blank"), [("", "item-9", "impression_id"), ("imp-1", "", "item_id"), ("  ", "item-9", "impression_id")]
    )
    async def test_a_blank_id_is_refused_and_records_nothing(self, impression_id: str, item_id: str, blank: str) -> None:
        api = _CatalogApi()

        async with Client(_server(api)) as client:
            result = await client.call_tool("record_recommendation_outcome", {"impression_id": impression_id, "item_id": item_id, "outcome": "saved"})

        assert result.is_error is True
        assert _payload(result)["error"] == f"Invalid {blank}: must not be empty"
        assert api.requests == []

    @pytest.mark.asyncio
    async def test_real_ids_are_still_recorded(self) -> None:
        api = _CatalogApi()

        async with Client(_server(api)) as client:
            result = await client.call_tool("record_recommendation_outcome", {"impression_id": "imp-1", "item_id": "item-9", "outcome": "saved"})

        assert result.is_error is False
        assert [json.loads(request.content) for request in api.requests] == [
            {"event_type": "recommendation.saved", "impression_id": "imp-1", "item_id": "item-9"}
        ]
