"""The tool text a model reads must say what the handler does: arguments, limits, valid ids.

A model picks and fills in a tool from its description and input schema alone, so each tool's
description has to name every argument the handler takes, state the limit the handler enforces
on it, and list the vocabulary the handler accepts, and the schema has to agree with the
handler's signature. These tests fail when a handler gains, loses or re-caps an argument, or a
vocabulary changes, without the text following.
"""

import inspect
import re

import pytest
from common.media import family_ids, medium_ids

from mcp_server.server import mcp
from mcp_server.tool_routing import (
    _CONSENT_PURPOSES,
    _RECOMMENDATION_OUTCOMES,
    _VALID_ENTITY_TYPES,
    _VALID_LOOKUP_PROVIDERS,
    _VALID_SEARCH_TYPES,
    TOOL_HANDLERS,
    _ListCap,
)


_HANDLERS = {handler.__name__: handler for handler in TOOL_HANDLERS}
# The MCP context and the elicitation answer are injected by the server, never supplied by a model.
_INJECTED = {"ctx", "confirmation"}
_CLOSED_SET = {"from_type", "to_type", "entity_type", "provider", "outcome", "purpose"}


async def _tools() -> dict[str, object]:
    return {tool.name: tool for tool in await mcp.list_tools()}


def _arguments(name: str) -> list[str]:
    return [p for p in inspect.signature(_HANDLERS[name]).parameters if p not in _INJECTED]


def _documented(description: str) -> set[str]:
    """Argument names in the description's `Args:` section."""
    return set(re.findall(r"^ {0,4}(\w+): ", description.split("Args:", 1)[-1], re.MULTILINE)) if "Args:" in description else set()


@pytest.mark.asyncio
async def test_every_handler_is_exposed_with_a_description() -> None:
    tools = await _tools()
    assert set(tools) == set(_HANDLERS)
    for name, tool in tools.items():
        assert tool.description, name


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_HANDLERS))
async def test_schema_and_description_name_exactly_the_handlers_arguments(name: str) -> None:
    tool = (await _tools())[name]
    expected = _arguments(name)
    assert list(tool.input_schema.get("properties", {})) == expected
    assert _documented(tool.description) == set(expected)
    required = [p for p in expected if inspect.signature(_HANDLERS[name]).parameters[p].default is inspect.Parameter.empty]
    assert tool.input_schema.get("required", []) == required


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(_HANDLERS))
async def test_description_states_each_enforced_limit(name: str) -> None:
    description = " ".join((await _tools())[name].description.split())
    for argument, cap in getattr(_HANDLERS[name], "__argument_caps__", {}).items():
        if argument in _CLOSED_SET:
            continue  # sized to its longest valid spelling; the description lists the spellings instead
        chars = cap.chars if isinstance(cap, _ListCap) else cap
        assert f"{chars:,}" in description or str(chars) in description, f"{name}.{argument} cap {chars} is not in the description"
    parameters = inspect.signature(_HANDLERS[name]).parameters
    if "limit" in parameters:
        assert "1-100" in description
    if "max_depth" in parameters:
        assert "1-10" in description


@pytest.mark.asyncio
async def test_description_lists_each_vocabulary_the_handler_accepts() -> None:
    tools = await _tools()
    text = {name: " ".join(tool.description.split()) for name, tool in tools.items()}
    for family in family_ids():
        assert family in text["search"]
    for medium in medium_ids():
        assert medium in text["search"]
    for value in _VALID_SEARCH_TYPES:
        assert value in text["search"]
    for value in _VALID_ENTITY_TYPES:
        assert all(value in text[tool] for tool in ("find_path", "get_trends"))
    for value in _VALID_LOOKUP_PROVIDERS:
        assert value in text["lookup_release"]
    for value in _RECOMMENDATION_OUTCOMES:
        assert value in text["record_recommendation_outcome"]
    for value in _CONSENT_PURPOSES:
        assert value in text["set_consent"]


@pytest.mark.asyncio
async def test_tool_text_has_no_internal_references() -> None:
    for name, tool in (await _tools()).items():
        assert not re.search(r"\bADR\b", tool.description), name
    assert not re.search(r"\bADR\b", mcp.instructions or "")


def test_server_instructions_name_every_catalog_tool() -> None:
    instructions = mcp.instructions or ""
    for name in ("search", "find_path", "get_trends", "get_graph_stats", "get_collaborators", "get_genre_tree", "lookup_release", "nlq_query"):
        assert f"'{name}'" in instructions, name
    assert "'get_*_details'" in instructions


@pytest.mark.asyncio
async def test_unknown_medium_error_lists_the_valid_medium_ids() -> None:
    from unittest.mock import MagicMock

    from mcp_server.server import search

    result = await search(MagicMock(), "x query", media=["cassette"])
    assert "cassette" in result["error"]
    for medium in ("tape_cassette", "vinyl_12", "optical_cd"):
        assert medium in result["error"]
