"""The tools' input schemas carry their rules, and a call that breaks one is refused readably.

Before this, `tools/list` published `limit` as a bare integer and every closed set (`types`,
`provider`, `outcome`, `purpose`, `entity_type`, `from_type`) as a bare string. `artist_id: 17199`
sent as a number was refused with pydantic's report and an errors.pydantic.dev link, `"١٢٣"` and
`"²"` passed `isdigit()` and reached the Catalog API as `/api/node/%D9%A1%D9%A2%D9%A3` and
`/api/node/%C2%B2`, and an extra argument `evil: 1` was dropped without a word. These tests
replay those calls through a real MCP client, with the HTTP client patched so a refusal can be
shown to send nothing.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import TYPE_CHECKING, Any, get_args
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from common.events import consent_purposes, event_types
from mcp import Client
from mcp.server import MCPServer

from mcp_server.catalog_api import AppContext
from mcp_server.registration import GrooveMapServer, register_tools
from mcp_server.server import get_artist_details, get_collaborators, mcp
from mcp_server.tool_routing import ConsentPurpose, EntityType, LookupProvider, RecommendationOutcome, SearchType


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from mcp.types import CallToolResult


def _server(handler: Callable[[httpx.Request], httpx.Response], *, app_token: str | None = None) -> GrooveMapServer:
    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[AppContext]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            yield AppContext(client=client, base_url="http://catalog-api", app_token=app_token)

    server = GrooveMapServer("argument-rules", lifespan=lifespan)
    register_tools(server)
    return server


def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


async def _refused(tool: str, arguments: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Call `tool` with the HTTP client's `send` patched out; assert it was refused and nothing was sent."""
    with patch.object(httpx.AsyncClient, "send", new=AsyncMock()) as send:
        async with Client(_server(_ok, **kwargs)) as client:
            result = await client.call_tool(tool, arguments)
    send.assert_not_called()
    assert result.is_error is True
    payload = _payload(result)
    assert payload["detail"] == "No request was sent to the Catalog API."
    for leak in ("pydantic", "validation error", "Error executing tool", "Arguments", "input_value"):
        assert leak not in payload["error"], payload["error"]
    return payload


def _payload(result: CallToolResult) -> dict[str, Any]:
    (content,) = result.content
    return json.loads(content.text)  # type: ignore[union-attr]


async def _schemas() -> dict[str, dict[str, Any]]:
    return {tool.name: tool.input_schema for tool in await mcp.list_tools()}


class TestPublishedSchemas:
    @pytest.mark.asyncio
    async def test_every_schema_is_closed_to_undeclared_arguments(self) -> None:
        schemas = await _schemas()
        assert {name: schema.get("additionalProperties") for name, schema in schemas.items()} == dict.fromkeys(schemas, False)

    @pytest.mark.asyncio
    async def test_each_closed_set_is_an_enum(self) -> None:
        schemas = await _schemas()
        enums = {
            ("find_path", "from_type"): EntityType,
            ("find_path", "to_type"): EntityType,
            ("get_trends", "entity_type"): EntityType,
            ("lookup_release", "provider"): LookupProvider,
            ("record_recommendation_outcome", "outcome"): RecommendationOutcome,
            ("set_consent", "purpose"): ConsentPurpose,
        }
        for (tool, argument), literal in enums.items():
            assert schemas[tool]["properties"][argument]["enum"] == list(get_args(literal)), (tool, argument)

    @pytest.mark.asyncio
    async def test_limits_and_depth_carry_the_producers_ranges(self) -> None:
        schemas = await _schemas()
        for tool, argument, low, high in (("search", "limit", 1, 100), ("get_collaborators", "limit", 1, 100), ("find_path", "max_depth", 1, 10)):
            prop = schemas[tool]["properties"][argument]
            assert (prop["type"], prop["minimum"], prop["maximum"]) == ("integer", low, high), (tool, argument)

    @pytest.mark.asyncio
    async def test_ids_are_published_as_a_number_or_an_ascii_digit_string(self) -> None:
        schemas = await _schemas()
        for tool, argument in (
            ("get_artist_details", "artist_id"),
            ("get_label_details", "label_id"),
            ("get_release_details", "release_id"),
            ("get_collaborators", "artist_id"),
        ):
            assert schemas[tool]["properties"][argument]["anyOf"] == [
                {"type": "integer", "minimum": 1, "maximum": 2**63 - 1},
                {"type": "string", "pattern": "^0*[1-9][0-9]*$", "maxLength": 19},
            ], tool

    @pytest.mark.asyncio
    async def test_search_types_publish_the_four_types_as_a_pattern(self) -> None:
        import re

        prop = (await _schemas())["search"]["properties"]["types"]
        pattern = re.compile(prop["pattern"])
        assert prop["maxLength"] == 64
        for accepted in ("artist,label,master,release", "Artist, release", "", " ,master,"):
            assert pattern.fullmatch(accepted), accepted
        for refused in ("song", "artist,podcast", "artistlabel"):
            assert not pattern.fullmatch(refused), refused


class TestClosedSetsMatchTheVendoredVocabularies:
    """A Literal here that drifts from the vocabulary groovemap-runtime vendors fails here."""

    def test_lookup_providers_are_the_identifier_vocabularys_alias_namespaces(self) -> None:
        vocabulary = json.loads(files("common.identifier_vocabulary").joinpath("identifier-types.json").read_text(encoding="utf-8"))
        assert set(get_args(LookupProvider)) == {namespace["provider"] for namespace in vocabulary["alias_namespaces"]}

    def test_recommendation_outcomes_are_the_recommendation_events_bar_the_impression(self) -> None:
        recommendation = {event.removeprefix("recommendation.") for event in event_types() if event.startswith("recommendation.")}
        assert set(get_args(RecommendationOutcome)) == recommendation - {"shown"}

    def test_consent_purposes_are_the_event_vocabularys(self) -> None:
        assert get_args(ConsentPurpose) == consent_purposes()

    def test_search_and_entity_types_are_the_sets_the_wire_producer_answers_from(self) -> None:
        # The promoted route contract declares no vocabulary for these yet; the producer's own
        # sets at the promoted commit are what the adapter publishes.
        assert get_args(SearchType) == ("artist", "label", "master", "release")
        assert get_args(EntityType) == ("artist", "genre", "label", "style")


class TestIds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("sent", "path"), [(17199, "/api/node/17199"), ("17199", "/api/node/17199"), ("007", "/api/node/7")])
    async def test_an_id_as_a_number_or_a_string_reaches_its_canonical_route(self, sent: object, path: str) -> None:
        seen: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return _ok(request)

        async with Client(_server(record)) as client:
            result = await client.call_tool("get_artist_details", {"artist_id": sent})

        assert result.is_error is False
        assert _payload(result) == {"ok": True}
        (request,) = seen
        assert request.url.raw_path.decode() == path + "?type=artist"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sent", ["١٢٣", "²", "", "1" * 20, "9" * 19, "0", 0, -5, 2**63, True, 1.5, "12a", " 12"])
    @pytest.mark.parametrize("tool", ["get_artist_details", "get_label_details", "get_release_details", "get_collaborators"])
    async def test_anything_but_a_positive_ascii_id_is_refused_before_any_request(self, tool: str, sent: object) -> None:
        argument = tool.removeprefix("get_").removesuffix("_details") + "_id" if tool != "get_collaborators" else "artist_id"

        payload = await _refused(tool, {argument: sent})

        assert payload["error"].startswith(f"Invalid {argument}: must be a Discogs id: a whole number from 1 to {2**63 - 1}")
        assert "ASCII digits" in payload["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sent", ["١٢٣", "²", "", "1" * 20])
    async def test_a_direct_call_refuses_the_same_ids(self, sent: str) -> None:
        """The handler applies the rule itself, so a Python caller that skips the schema is refused too."""
        ctx = MagicMock()
        ctx.request_context.lifespan_context = AppContext(client=MagicMock(spec=httpx.AsyncClient), base_url="http://catalog-api")

        for result in (await get_artist_details(ctx=ctx, artist_id=sent), await get_collaborators(ctx=ctx, artist_id=sent)):
            assert result["error"].startswith("Invalid artist_id") or result["error"].startswith("artist_id is too long")
        ctx.request_context.lifespan_context.client.stream.assert_not_called()


class TestRefusals:
    @pytest.mark.asyncio
    async def test_an_unknown_argument_is_refused_and_named(self) -> None:
        payload = await _refused("get_artist_details", {"artist_id": "17199", "evil": 1})

        assert payload["error"] == "Unknown argument(s): evil. get_artist_details accepts only: artist_id"

    @pytest.mark.asyncio
    async def test_an_argument_to_a_tool_that_takes_none_is_refused(self) -> None:
        payload = await _refused("get_graph_stats", {"evil": 1})

        assert payload["error"] == "Unknown argument(s): evil. get_graph_stats takes no arguments"

    @pytest.mark.asyncio
    async def test_the_injected_parameters_cannot_be_supplied(self) -> None:
        payload = await _refused("set_consent", {"purpose": "product_analytics", "granted": True, "confirmation": {"grant": True}}, app_token="t")

        assert payload["error"].startswith("Unknown argument(s): confirmation.")

    @pytest.mark.asyncio
    async def test_an_overlong_unknown_name_is_not_repeated_whole(self) -> None:
        payload = await _refused("get_graph_stats", {"x" * 10_000: 1})

        assert len(payload["error"]) < 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "arguments", "error"),
        [
            ("search", {"query": "Miles", "limit": 500}, "Invalid limit: must be a whole number from 1 to 100"),
            ("search", {"query": "Miles", "limit": 0}, "Invalid limit: must be a whole number from 1 to 100"),
            ("search", {"query": "Miles", "limit": "lots"}, "Invalid limit: must be a whole number from 1 to 100"),
            ("get_collaborators", {"artist_id": 1, "limit": 101}, "Invalid limit: must be a whole number from 1 to 100"),
            (
                "find_path",
                {"from_name": "A", "from_type": "artist", "to_name": "B", "to_type": "artist", "max_depth": 11},
                "Invalid max_depth: must be a whole number from 1 to 10",
            ),
            (
                "find_path",
                {"from_name": "A", "from_type": "song", "to_name": "B", "to_type": "artist"},
                "Invalid from_type: must be one of artist, genre, label, style",
            ),
            ("get_trends", {"name": "Jazz", "entity_type": "podcast"}, "Invalid entity_type: must be one of artist, genre, label, style"),
            ("lookup_release", {"provider": "isbn", "value": "1"}, "Invalid provider: must be one of barcode, catalog_number, matrix"),
            (
                "search",
                {"query": "Miles", "types": "artist,song"},
                "Invalid types: has unknown type(s) song; each comma-separated entry must be one of artist, label, master, release (any case)",
            ),
            ("get_artist_details", {}, "Missing artist_id: this argument is required and must be"),
        ],
    )
    async def test_a_broken_rule_is_refused_with_the_argument_rule_and_allowed_values(self, tool: str, arguments: dict[str, Any], error: str) -> None:
        payload = await _refused(tool, arguments)

        assert payload["error"].startswith(error)

    @pytest.mark.asyncio
    async def test_a_string_for_a_list_argument_says_a_list_of_strings(self) -> None:
        payload = await _refused("search", {"query": "Miles", "country": "Japan"})

        assert payload["error"].startswith("Invalid country: must be a list of strings")
        assert "a string or null" not in payload["error"]

    @pytest.mark.asyncio
    async def test_each_broken_argument_is_named_once(self) -> None:
        payload = await _refused("find_path", {"from_name": "A", "from_type": "Song", "to_name": "B", "to_type": "artist", "max_depth": 0})

        assert (
            payload["error"]
            == "Invalid from_type: must be one of artist, genre, label, style; Invalid max_depth: must be a whole number from 1 to 10"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "error"),
        [
            ("record_recommendation_outcome", "Invalid outcome: must be one of opened, saved, dismissed, hidden"),
            ("set_consent", "Invalid purpose: must be one of product_analytics, model_training"),
        ],
    )
    async def test_the_delegated_closed_sets_are_refused_before_the_delegation_check(self, tool: str, error: str) -> None:
        arguments = (
            {"impression_id": "i", "item_id": "x", "outcome": "loved"}
            if tool == "record_recommendation_outcome"
            else {"purpose": "ads", "granted": False}
        )

        payload = await _refused(tool, arguments, app_token="t")

        assert payload["error"] == error


class TestCaseInsensitiveSetsStillFold:
    @pytest.mark.asyncio
    async def test_a_capitalised_entity_type_is_sent_lower_case(self) -> None:
        seen: list[httpx.Request] = []

        def record(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return _ok(request)

        async with Client(_server(record)) as client:
            result = await client.call_tool("get_trends", {"name": "Jazz", "entity_type": "Genre"})

        assert result.is_error is False
        (request,) = seen
        assert request.url.params["type"] == "genre"


def test_registering_on_a_plain_server_is_refused() -> None:
    """A plain MCPServer would publish the tools without their argument policy."""
    with pytest.raises(TypeError, match="GrooveMapServer"):
        register_tools(MCPServer("plain"))
