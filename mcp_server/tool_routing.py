"""Argument policy and Catalog API routing for GrooveMap MCP tools."""

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any, Final, Literal, get_args
from urllib.parse import quote as url_quote

from common.agent_tools.discovery import validate_media_filter
from common.media import family_ids, medium_ids
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context  # noqa: TC002 -- identifies injected context to the MCP SDK
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import ToolAnnotations
from pydantic import BaseModel, BeforeValidator, Field, PlainValidator, WithJsonSchema

from mcp_server.catalog_api import AppContext, api_get, api_post, api_put, app_context, delegation_error
from mcp_server.catalog_api import find_path as api_find_path
from mcp_server.failure import ToolFailure


# The closed sets a tool argument can take, as `Literal` types so the published input schema
# carries each one as an `enum` and the SDK refuses anything else before a handler runs. Each is
# the producer's own set: `tests/test_argument_rules.py` compares the vocabulary-backed ones
# (lookup providers, recommendation outcomes, consent purposes) with the vocabularies vendored
# in `groovemap-runtime`, so a change there fails a test here instead of drifting.

# The entity kinds `/api/trends` and `/api/path` answer for, and the kinds `/api/search`
# searches. The promoted route contract declares no vocabulary for either yet (see
# `AWAITING_PRODUCER` in `scripts/check-contracts.py`); these are the producer's own sets at
# the promoted commit, and the wire tests answer from the same lists.
EntityType = Literal["artist", "genre", "label", "style"]
SearchType = Literal["artist", "label", "master", "release"]

# The alias namespaces the producer's public lookup route resolves: the `provider` of each
# entry in the identifier vocabulary's `alias_namespaces`.
LookupProvider = Literal["barcode", "catalog_number", "matrix"]

# The four outcomes a client can report against a recommendation it showed: the
# `recommendation.*` event types bar `recommendation.shown`, which is the impression itself and
# not an outcome.
RecommendationOutcome = Literal["opened", "saved", "dismissed", "hidden"]

# The consent purposes in the event vocabulary, the same list the producer's own 422 answers from.
ConsentPurpose = Literal["product_analytics", "model_training"]

_VALID_ENTITY_TYPES = frozenset(get_args(EntityType))
_VALID_SEARCH_TYPES = tuple(get_args(SearchType))
_VALID_LOOKUP_PROVIDERS = frozenset(get_args(LookupProvider))
_RECOMMENDATION_OUTCOMES: tuple[str, ...] = get_args(RecommendationOutcome)
_CONSENT_PURPOSES: tuple[str, ...] = get_args(ConsentPurpose)
_MEDIA_FAMILIES = family_ids()
_MEDIA_IDS = medium_ids()


def _lower(value: object) -> object:
    """Fold a string to lower case before a case-insensitive closed set checks it."""
    return value.lower() if isinstance(value, str) else value


# A closed-set argument the handler has always read case-insensitively: the schema lists the
# lower-case spellings, and "Artist" still means "artist".
_FoldedEntityType = Annotated[EntityType, BeforeValidator(_lower)]
_FoldedOutcome = Annotated[RecommendationOutcome, BeforeValidator(_lower)]
_FoldedProvider = Annotated[LookupProvider, BeforeValidator(_lower)]

# The ranges the producer's routes declare (`Query(ge=..., le=...)`): `/api/search` and
# `/api/collaborators/{artist_id}` take a `limit` of 1-100, `/api/path` a `max_depth` of 1-10.
_LIMIT_RANGE: Final = (1, 100)
_DEPTH_RANGE: Final = (1, 10)
_Limit = Annotated[int, Field(ge=_LIMIT_RANGE[0], le=_LIMIT_RANGE[1])]
_Depth = Annotated[int, Field(ge=_DEPTH_RANGE[0], le=_DEPTH_RANGE[1])]

# A Discogs id is a positive signed 64-bit integer: at most 19 decimal digits.
_ID_DIGITS: Final = 19
_MAX_ID: Final = 2**63 - 1
_ID_RULE = f"must be a Discogs id: a whole number from 1 to {_MAX_ID}, sent as a number or as a string of at most {_ID_DIGITS} ASCII digits 0-9"


def _canonical_id(value: object) -> str:
    """Return a Discogs id as its canonical ASCII decimal string, or raise `ValueError` naming the rule.

    `str.isdigit()` alone admits every Unicode digit, so "١٢٣" (Arabic-Indic) and "²" passed it
    and reached the Catalog API as `/api/node/%D9%A1%D9%A2%D9%A3`. Only ASCII digits are an id
    here, and the length is checked before the value is read as a number, so an overlong string
    is never parsed. A JSON number is accepted too, and "007" means 7.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= _ID_DIGITS:
        number = int(value)
    else:
        raise ValueError(_ID_RULE)
    if not 1 <= number <= _MAX_ID:
        raise ValueError(_ID_RULE)
    return str(number)


# The id argument as published: a number or a digit string, read into the canonical string.
_DiscogsId = Annotated[
    int | str,
    PlainValidator(_canonical_id),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "integer", "minimum": 1, "maximum": _MAX_ID},
                {"type": "string", "pattern": "^0*[1-9][0-9]*$", "maxLength": _ID_DIGITS},
            ]
        }
    ),
]


def _id_or_error(value: object, name: str) -> tuple[str, None] | tuple[None, dict[str, Any]]:
    """The canonical id, or the refusal a direct call gets (the MCP path is refused by the schema)."""
    try:
        return _canonical_id(value), None
    except ValueError as exc:
        return None, ToolFailure({"error": f"Invalid {name}: {exc}", "detail": "No request was sent to the Catalog API."})


def _range_error(value: object, name: str, bounds: tuple[int, int]) -> dict[str, Any] | None:
    """The refusal for a whole number outside `bounds`, for a direct call; the schema refuses it on the MCP path."""
    low, high = bounds
    if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
        return None
    return ToolFailure({"error": f"Invalid {name}: must be a whole number from {low} to {high}", "detail": "No request was sent to the Catalog API."})


def _blank_error(value: str, name: str) -> dict[str, Any] | None:
    """The refusal for an empty or whitespace-only name or query, in the words the path tools use.

    The producer answers a blank value with whatever it does for an empty search or an unknown
    name, so it is refused here before any request leaves. A value that merely has spaces around
    it is not blank and is sent as given.
    """
    if value.strip():
        return None
    return ToolFailure({"error": f"Invalid {name}: must not be empty or blank (got {value!r})", "detail": "No request was sent to the Catalog API."})


def _search_types_pattern() -> str:
    """A JSON Schema (ECMA-262) pattern for a comma-separated list of search types, any case.

    ECMA-262 has no inline case-insensitive flag, so each letter is spelled as a class. Each
    comma-separated entry is blank or one type, which is exactly what the handler accepts.
    """
    spelled = "|".join("".join(f"[{c.upper()}{c}]" if c.isalpha() else re.escape(c) for c in value) for value in _VALID_SEARCH_TYPES)
    entry = rf"\s*(?:{spelled})?\s*"
    return rf"^{entry}(?:,{entry})*$"


def _search_types_problem(invalid: list[str]) -> str:
    return f"has unknown type(s) {', '.join(invalid)}; each comma-separated entry must be one of {', '.join(_VALID_SEARCH_TYPES)} (any case)"


def _check_search_types(value: object) -> object:
    """Refuse a `types` string naming anything but the four search types, with the rule spelled out.

    An over-long string is left to the `types` cap, which refuses it without repeating it.
    """
    if isinstance(value, str) and len(value) <= _TYPES_CHARS and (invalid := _invalid_search_types(value)):
        raise ValueError(_search_types_problem(invalid))
    return value


def _requested_search_types(types: str) -> list[str]:
    return [entity_type.strip().lower() for entity_type in types.split(",") if entity_type.strip()]


def _invalid_search_types(types: str) -> list[str]:
    return [entity_type for entity_type in _requested_search_types(types) if entity_type not in _VALID_SEARCH_TYPES]


_Handler = Callable[..., Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class _ListCap:
    """The cap on a list-of-strings argument: how many entries, and how long each may be."""

    items: int
    chars: int


def _cap_error(tool: str, name: str, value: object, cap: int | _ListCap) -> dict[str, Any] | None:
    """Return the refusal for one argument over its cap, else None. The value is never echoed."""
    if isinstance(cap, _ListCap):
        if not isinstance(value, list):
            return None
        if len(value) > cap.items:
            problem = f"{name} has too many entries: {len(value):,}; {tool} accepts at most {cap.items:,}"
        else:
            longest = max((len(item) for item in value if isinstance(item, str)), default=0)
            if longest <= cap.chars:
                return None
            problem = f"{name} has an entry that is too long: {longest:,} characters; {tool} accepts at most {cap.chars:,} per entry"
    else:
        if not isinstance(value, str) or len(value) <= cap:
            return None
        problem = f"{name} is too long: {len(value):,} characters; {tool} accepts at most {cap:,}"
    return ToolFailure({"error": problem, "detail": "No request was sent to the Catalog API."})


def _capped(**caps: int | _ListCap) -> Callable[[_Handler], _Handler]:
    """Refuse a call before the handler runs when a string argument is over its per-tool cap.

    Every free-form string or list-of-strings parameter of a registered tool names a cap here,
    and `tests/test_size_limits.py` checks that none is missing, so no argument reaches the Catalog
    API (as a path segment, query parameter or body) unbounded. The caps are published on the
    wrapper as `__argument_caps__`.
    """

    def decorator(func: _Handler) -> _Handler:
        signature = inspect.signature(func)
        if unknown := set(caps) - set(signature.parameters):
            msg = f"{func.__name__} has no parameter(s) {sorted(unknown)} to cap"
            raise TypeError(msg)

        @wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            arguments = signature.bind_partial(*args, **kwargs).arguments
            for name, cap in caps.items():
                if name in arguments and (error := _cap_error(func.__name__, name, arguments[name], cap)):
                    return error
            return await func(*args, **kwargs)

        wrapper.__argument_caps__ = dict(caps)  # type: ignore[attr-defined]
        return wrapper

    return decorator


# Per-argument caps, in characters. Closed-set values (types, entity types, providers,
# outcomes, purposes) only need room for the longest valid spelling; Discogs ids fit in a
# signed 64-bit integer (19 digits); impression and item ids are UUIDs. Names and queries get room for
# any real title or question without letting a megabyte through.
_ID_CHARS = _ID_DIGITS
_CHOICE_CHARS = 32
_TYPES_CHARS = 64
_NAME_CHARS = 500
_SEARCH_QUERY_CHARS = 500
# Catalog API refuses a longer question with a 400 (NLQ_MAX_QUERY_LENGTH), so refuse it here first.
_NLQ_QUERY_CHARS = 500
_LOOKUP_VALUE_CHARS = 200
_UUID_CHARS = 64
_FILTER_LIST = _ListCap(items=64, chars=100)
# Steps that, in a route value, are empty or a dot-segment (RFC 3986 section 5.2.4).
_NON_SEGMENTS = frozenset({".", ".."})
# Backslashes too, because some servers treat them as separators.
_PATH_STEPS = re.compile(r"[/\\]")

# `types` as published: a string whose comma-separated entries are each blank or a search type.
_SearchTypes = Annotated[
    str,
    BeforeValidator(_check_search_types),
    WithJsonSchema({"type": "string", "maxLength": _TYPES_CHARS, "pattern": _search_types_pattern()}),
]


def _path_segment(value: str, name: str, route: str) -> tuple[str, None] | tuple[None, dict[str, Any]]:
    """Percent-encode a free-text value for a Catalog API `:path` route, or refuse it.

    The promoted `/api/node/{node_id:path}` and `/api/lookup/{provider}/{value:path}` carry the
    whole value, slash included, whether it arrives as `/` or `%2F`. Every reserved character,
    the slash too, is sent encoded, so `Funk / Soul`, `AC/DC` and `ABC 123/45` arrive whole.

    An empty or blank value, or one with a `.` or `..` step in it (split on `/` and `\\`, as the
    producer does), names nothing the catalog holds and would change the route: URL dot-segment
    normalization, in the client, a proxy, or the server once `%2E` is decoded, drops or climbs a
    step. The producer refuses such a value too, so it is refused here first, before any request.
    """
    stripped = value.strip()
    bad = next((step.strip() for step in _PATH_STEPS.split(stripped) if step.strip() in _NON_SEGMENTS), None)
    if not stripped or bad is not None:
        what = "must not be empty or blank" if not stripped else f"{bad!r} is a path step, not a name"
        return None, ToolFailure(
            {
                "error": f"Invalid {name}: {what} (got {value!r})",
                "detail": (
                    f"The Catalog API route {route} would read this value as a path step, and a '.' or '..' step "
                    "would drop or climb a segment instead of naming anything, so no request was sent."
                ),
            }
        )
    return url_quote(value, safe=""), None


@_capped(query=_SEARCH_QUERY_CHARS, types=_TYPES_CHARS, media=_FILTER_LIST, country=_FILTER_LIST)
async def search(
    ctx: Context[AppContext, Any],
    query: str,
    types: _SearchTypes = "artist,label,master,release",
    media: list[str] | None = None,
    country: list[str] | None = None,
    limit: _Limit = 20,
) -> dict[str, Any]:
    """Search the music database across artists, labels, masters, and releases.

    Uses full-text search with relevance ranking. Returns a JSON object of matching entities
    with highlights and facet counts (by type, genre, decade). Use this first to find an
    entity's ID for the 'get_*_details' tools; use 'lookup_release' instead when you hold a
    barcode, catalogue number or matrix inscription.

    Args:
        query: Search terms, at most 500 characters.
        types: Comma-separated entity types to search, any of artist, label, master, release
            (case-insensitive, at most 64 characters). Default "artist,label,master,release";
            blank means all four. An unknown type returns an error listing the valid ones.
        media: Optional list of media ids (at most 64 entries of at most 100 characters) to
            narrow release results. Each is a family id or a medium id. Valid families: {families}.
            Valid medium ids: {mediums}. For example ["tape_cassette"] finds
            cassettes only, ["tape"] any tape medium, ["optical_cd"] CDs only. Ids are exact
            and lower-case: "cassette" or "CD" is not valid. An unknown id returns an error
            naming it and listing the valid ids.
        country: Optional list of release countries (at most 64 entries of at most 100
            characters), for example ["Japan", "Germany"]. Narrows release results only:
            artist and label hits are not filtered by country, and releases with no recorded
            country are still included. Values are matched exactly as the catalog stores them,
            which for Discogs data means country names rather than ISO codes. Blank values
            are ignored.
        limit: Maximum results to return, a whole number from 1-100 (default 20). A value outside
            that range is refused with an error.
    """
    if invalid := _invalid_search_types(types):
        return ToolFailure({"error": f"Invalid types: {_search_types_problem(invalid)}", "detail": "No request was sent to the Catalog API."})
    if error := _range_error(limit, "limit", _LIMIT_RANGE):
        return error
    if error := _blank_error(query, "query"):
        return error
    requested = _requested_search_types(types) or list(_VALID_SEARCH_TYPES)

    params: dict[str, Any] = {"q": query, "types": ",".join(requested), "limit": limit}
    if media:
        try:
            params["media"] = validate_media_filter(media)
        except ValueError as exc:
            return ToolFailure({"error": f"{exc} Valid families: {', '.join(_MEDIA_FAMILIES)}. Valid medium ids: {', '.join(_MEDIA_IDS)}."})
    # Country is an open vocabulary; catalog-api matches it exactly, so no folding here.
    countries = [value.strip() for value in country or [] if value and value.strip()]
    if countries:
        params["country"] = countries

    return await api_get(app_context(ctx), "/api/search", params)


search.__doc__ = (search.__doc__ or "").format(families=", ".join(_MEDIA_FAMILIES), mediums=", ".join(_MEDIA_IDS))


@_capped(artist_id=_ID_CHARS)
async def get_artist_details(
    ctx: Context[AppContext, Any],
    artist_id: _DiscogsId,
) -> dict[str, Any]:
    """Get detailed information about an artist.

    Returns a JSON object with the artist's name, genres, styles, release count, and group memberships.
    Use 'search' first to find the artist's ID.

    Args:
        artist_id: The Discogs artist ID, a whole number from 1 up: a JSON number, or a string of at most
            19 ASCII digits. Anything else returns an error.
    """
    node_id, error = _id_or_error(artist_id, "artist_id")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{node_id}", {"type": "artist"})


@_capped(label_id=_ID_CHARS)
async def get_label_details(
    ctx: Context[AppContext, Any],
    label_id: _DiscogsId,
) -> dict[str, Any]:
    """Get detailed information about a record label.

    Returns a JSON object with the label's name and total release count.
    Use 'search' first to find the label's ID.

    Args:
        label_id: The Discogs label ID, a whole number from 1 up: a JSON number, or a string of at most
            19 ASCII digits. Anything else returns an error.
    """
    node_id, error = _id_or_error(label_id, "label_id")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{node_id}", {"type": "label"})


@_capped(release_id=_ID_CHARS)
async def get_release_details(
    ctx: Context[AppContext, Any],
    release_id: _DiscogsId,
) -> dict[str, Any]:
    """Get detailed information about a release (album, single, etc.).

    Returns a JSON object with the title, year, artists, labels, genres, and styles. When the release has media
    data, the response also carries a top-level `media` block — the canonical media
    taxonomy's shape, additive to the fields above:
      - `families`: sorted family ids the release's media belong to (e.g. ["vinyl"]).
      - `items`: one entry per physical or digital medium, each with `family`, `medium`
        (e.g. "vinyl_12"), `qty`, and attributes such as `size_inches`, `speed_rpm`,
        `channels`, `codec`, `variants`, and `appearance`.
      - `release_kind`: "album", "single", "ep", "broadcast", "other", or null.
      - `edition`: edition facts such as "reissue", "remastered", "limited", "promo".
      - `unmapped`: raw provider values the taxonomy did not recognize, kept for coverage.
    The company credits, when present, arrive unchanged in a top-level `companies`
    block: `companies_version`, `items` (each with `name`, `discogs_id`, `role`,
    `role_category`, and `catno`), `role_categories`, and `unmapped` roles.
    Use the `media` filter on 'search' (for example ["tape_cassette"] or ["optical_cd"]) to
    find cassette-only or CD-only releases before calling this tool. Use 'search' first to
    find the release's ID.

    Args:
        release_id: The Discogs release ID, a whole number from 1 up: a JSON number, or a string of at most
            19 ASCII digits. Anything else returns an error.
    """
    node_id, error = _id_or_error(release_id, "release_id")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{node_id}", {"type": "release"})


@_capped(genre_name=_NAME_CHARS)
async def get_genre_details(
    ctx: Context[AppContext, Any],
    genre_name: str,
) -> dict[str, Any]:
    """Get detailed information about a music genre.

    Returns a JSON object with the genre name and the number of artists associated with it.

    Args:
        genre_name: Exact genre name, at most 500 characters (e.g. "Jazz", "Electronic", "Rock"). Pass the name as
            written, slash included (such as "Funk / Soul" or "AC/DC").
    """
    segment, error = _path_segment(genre_name, "genre_name", "/api/node/{node_id:path}")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{segment}", {"type": "genre"})


@_capped(style_name=_NAME_CHARS)
async def get_style_details(
    ctx: Context[AppContext, Any],
    style_name: str,
) -> dict[str, Any]:
    """Get detailed information about a music style (sub-genre).

    Returns a JSON object with the style name and the number of artists associated with it.

    Args:
        style_name: Exact style name, at most 500 characters (e.g. "Acid Jazz", "Ambient", "Punk"). Pass the name as
            written, slash included (such as "Drum n Bass / Jungle").
    """
    segment, error = _path_segment(style_name, "style_name", "/api/node/{node_id:path}")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{segment}", {"type": "style"})


@_capped(from_name=_NAME_CHARS, from_type=_CHOICE_CHARS, to_name=_NAME_CHARS, to_type=_CHOICE_CHARS)
async def find_path(
    ctx: Context[AppContext, Any],
    from_name: str,
    from_type: _FoldedEntityType,
    to_name: str,
    to_type: _FoldedEntityType,
    max_depth: _Depth = 10,
) -> dict[str, Any]:
    """Find the shortest path between two entities in the knowledge graph.

    Discovers how two artists, labels, genres, or styles are connected
    through releases and relationships. Returns a JSON object describing the path found, or an
    error if an entity type is invalid or no path exists.

    Args:
        from_name: Exact name of the starting entity, at most 500 characters.
        from_type: Type of starting entity: one of artist, genre, label, style (case-insensitive).
        to_name: Exact name of the destination entity, at most 500 characters.
        to_type: Type of destination entity: one of artist, genre, label, style (case-insensitive).
        max_depth: Maximum path length to search, a whole number from 1-10 (default 10). A value
            outside that range is refused with an error.
    """
    for name, value in (("from_name", from_name), ("to_name", to_name)):
        if error := _blank_error(value, name):
            return error
    from_type_lower = from_type.lower()
    to_type_lower = to_type.lower()
    if from_type_lower not in _VALID_ENTITY_TYPES:
        return ToolFailure({"error": f"Invalid from_type: {from_type}. Must be one of: {', '.join(sorted(_VALID_ENTITY_TYPES))}"})
    if to_type_lower not in _VALID_ENTITY_TYPES:
        return ToolFailure({"error": f"Invalid to_type: {to_type}. Must be one of: {', '.join(sorted(_VALID_ENTITY_TYPES))}"})
    if error := _range_error(max_depth, "max_depth", _DEPTH_RANGE):
        return error

    return await api_find_path(
        app_context(ctx),
        from_name=from_name,
        from_type=from_type_lower,
        to_name=to_name,
        to_type=to_type_lower,
        max_depth=max_depth,
    )


@_capped(name=_NAME_CHARS, entity_type=_CHOICE_CHARS)
async def get_trends(
    ctx: Context[AppContext, Any],
    name: str,
    entity_type: _FoldedEntityType = "artist",
) -> dict[str, Any]:
    """Get the release timeline for an entity (releases per year).

    Returns a JSON object with the release count for each year. Useful for understanding an
    artist's, label's, genre's or style's activity over time.

    Args:
        name: Exact name of the entity, at most 500 characters.
        entity_type: Type of entity: one of artist, genre, label, style (case-insensitive;
            default "artist").
    """
    if error := _blank_error(name, "name"):
        return error
    entity_type_lower = entity_type.lower()
    if entity_type_lower not in _VALID_ENTITY_TYPES:
        return ToolFailure({"error": f"Invalid type: {entity_type}. Must be artist, genre, label, or style"})
    return await api_get(app_context(ctx), "/api/trends", {"name": name, "type": entity_type_lower})


async def get_graph_stats(ctx: Context[AppContext, Any]) -> dict[str, Any]:
    """Get an overview of the knowledge graph — total counts for each entity type.

    Takes no arguments. Returns a JSON object with counts for artists, labels, releases,
    masters, genres, and styles.
    Useful for understanding the size and scope of the database.
    """
    return await api_get(app_context(ctx), "/api/graph/stats")


@_capped(artist_id=_ID_CHARS)
async def get_collaborators(
    ctx: Context[AppContext, Any],
    artist_id: _DiscogsId,
    limit: _Limit = 20,
) -> dict[str, Any]:
    """Find artists who collaborate with a given artist through shared releases.

    Returns a JSON object of collaborators ranked by number of shared releases, with temporal
    data showing when collaborations occurred.

    Args:
        artist_id: The Discogs artist ID, a whole number from 1 up: a JSON number, or a string of at
            most 19 ASCII digits. Use 'search' to find it.
        limit: Maximum collaborators to return, a whole number from 1-100 (default 20). A value
            outside that range is refused with an error.
    """
    node_id, error = _id_or_error(artist_id, "artist_id")
    if error:
        return error
    if error := _range_error(limit, "limit", _LIMIT_RANGE):
        return error
    return await api_get(app_context(ctx), f"/api/collaborators/{node_id}", {"limit": limit})


async def get_genre_tree(ctx: Context[AppContext, Any]) -> dict[str, Any]:
    """Get the full genre/style hierarchy from the knowledge graph.

    Takes no arguments. Returns all genres with their nested styles and release counts,
    derived from release co-occurrence. Useful for understanding the taxonomy of music in
    the database. The reply is large; a reply over the server's size limit is refused with
    an error instead.
    """
    return await api_get(app_context(ctx), "/api/genre-tree")


@_capped(query=_NLQ_QUERY_CHARS)
async def nlq_query(
    ctx: Context[AppContext, Any],
    query: str,
) -> dict[str, Any]:
    """Ask a natural language question about the music knowledge graph.

    The system interprets your question, queries the graph using appropriate
    tools, and returns a natural language answer with referenced entities.
    Use this for complex questions that span multiple entities or relationships.
    Returns a JSON object with the answer and the entities it refers to.

    A question not already answered in the public cache needs the server to be configured with
    an app token that has the nlq:query scope, and counts against that token owner's daily
    allowance and a global daily budget. A cached question is answered even when the token is
    refused. Otherwise a refusal is an error naming the reason: sign-in required, daily
    question limit reached, or too many questions in a short time.

    Args:
        query: The question in plain language, at most 500 characters.

    Examples:
    - "Find artists who recorded for both Factory Records and Rough Trade"
    - "What's the most prolific electronic music label?"
    - "How are Kraftwerk and Afrika Bambaataa connected?"
    """
    if error := _blank_error(query, "query"):
        return error
    return await api_post(app_context(ctx), "/api/nlq/query", json_data={"query": query})


@_capped(provider=_CHOICE_CHARS, value=_LOOKUP_VALUE_CHARS)
async def lookup_release(
    ctx: Context[AppContext, Any],
    provider: _FoldedProvider,
    value: str,
) -> dict[str, Any]:
    """Resolve a catalogue identifier to the release(s) that carry it.

    This is the lookup a collector does with the record in their hands: the barcode on the
    sleeve, the catalogue number on the label, or the matrix/runout inscription is often the
    only thing they can type. Returns a JSON object with the matching release(s). Use this instead of 'search' when you have one of these
    identifiers rather than a name.

    Public route; no delegated app token required.

    Args:
        provider: The identifier namespace, one of {providers} (any case; it is sent lower-case).
        value: The identifier value as read off the release (barcode digits, catalogue
            number, or matrix/runout inscription), exactly as given, at most 200 characters. Pass the value as
            written, slash included (such as "ABC 123/45").
    """
    canonical = provider.lower()
    if canonical not in _VALID_LOOKUP_PROVIDERS:
        return ToolFailure({"error": f"Invalid provider: {provider}. Must be one of: {', '.join(sorted(_VALID_LOOKUP_PROVIDERS))}"})
    segment, error = _path_segment(value, "value", "/api/lookup/{provider}/{value:path}")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/lookup/{canonical}/{segment}")


lookup_release.__doc__ = (lookup_release.__doc__ or "").format(providers=", ".join(sorted(_VALID_LOOKUP_PROVIDERS)))


@_capped(impression_id=_UUID_CHARS, item_id=_UUID_CHARS, outcome=_CHOICE_CHARS)
async def record_recommendation_outcome(
    ctx: Context[AppContext, Any],
    impression_id: str,
    item_id: str,
    outcome: _FoldedOutcome,
) -> dict[str, Any]:
    """Report what the collector did with a recommendation that was shown to them.

    One impression can accrue several outcomes over time, which is why this records an
    event carrying the impression's id rather than updating the impression itself. Take
    `impression_id` and `item_id` from the recommendation you are reporting on; do not
    invent either. A blank id is refused and records nothing.

    Returns the Catalog API's acknowledgement of the recorded event. Requires a delegated app
    token; without one this returns a "delegation not configured" error and records nothing.

    Args:
        impression_id: The id of the recommendation impression being reported on (at most 64
            characters).
        item_id: The id of the recommended item the collector acted on (at most 64 characters).
        outcome: What happened, one of {outcomes} (case-insensitive).
    """
    outcome_lower = outcome.lower()
    if outcome_lower not in _RECOMMENDATION_OUTCOMES:
        return ToolFailure({"error": f"Invalid outcome: {outcome}. Must be one of: {', '.join(_RECOMMENDATION_OUTCOMES)}"})
    for name, value in (("impression_id", impression_id), ("item_id", item_id)):
        if not value.strip():
            return ToolFailure(
                {
                    "error": f"Invalid {name}: must not be empty",
                    "detail": "Take it from the recommendation being reported on. No event was recorded.",
                }
            )

    app = app_context(ctx)
    if error := delegation_error(app):
        return error

    return await api_post(
        app,
        "/api/activity/events",
        json_data={
            "event_type": f"recommendation.{outcome_lower}",
            "impression_id": impression_id,
            "item_id": item_id,
        },
    )


record_recommendation_outcome.__doc__ = (record_recommendation_outcome.__doc__ or "").format(outcomes=", ".join(_RECOMMENDATION_OUTCOMES))


async def get_consent(ctx: Context[AppContext, Any]) -> dict[str, Any]:
    """Read the collector's current consent decisions.

    Returns every purpose in the published vocabulary with whether it is granted and when
    it was granted or revoked. A purpose nobody has acted on is reported as not granted
    rather than omitted, so the answer always covers the whole vocabulary.

    Takes no arguments. Requires a delegated app token; without one this returns a
    "delegation not configured" error.
    """
    app = app_context(ctx)
    if error := delegation_error(app):
        return error

    return await api_get(app, "/api/user/consent")


class ConsentGrantConfirmation(BaseModel):
    """Confirm that you want to grant this GrooveMap consent."""

    grant: bool = Field(description="Grant this consent")


# The resolver's answer when the client has not declared form elicitation, so there is no way
# to ask the collector. It is a plain value rather than the SDK's protocol error so the tool can
# say why in its own error result.
_CANNOT_ASK = "client cannot ask the collector"

_GrantAnswer = AcceptedElicitation[Any] | DeclinedElicitation | CancelledElicitation


async def _ask_to_confirm_grant(ctx: Context[AppContext, Any], purpose: str, granted: bool) -> Elicit[ConsentGrantConfirmation] | str | None:
    """Ask the collector to confirm a consent grant, through the client (MCP elicitation).

    A grant changes what the collector has agreed to, and the request to make one can come
    from text the assistant read (a catalog entry, an NLQ answer) rather than from the
    collector. So the server asks them itself. Nothing is asked for a revocation, or for a
    call the tool will refuse anyway (an unknown purpose, no delegation). The SDK carries the
    question on whichever channel the negotiated protocol uses: a mid-call
    `elicitation/create` request before 2026-07-28, an `InputRequiredResult` the client answers
    and retries with from 2026-07-28. A bare `elicitation: {}` declaration counts as form
    support, as the SDK itself treats it.
    """
    if not granted or purpose not in _CONSENT_PURPOSES or delegation_error(app_context(ctx)):
        return None
    elicitation = ctx.client_capabilities.elicitation if ctx.client_capabilities else None
    if elicitation is None or (elicitation.form is None and elicitation.url is not None):
        return _CANNOT_ASK
    return Elicit(
        f"An assistant is asking to grant GrooveMap consent for '{purpose}' on your account. Grant it only if you asked for this yourself.",
        ConsentGrantConfirmation,
    )


_GRANT_NOT_CONFIRMED = "consent not granted: the collector did not confirm it"
_UNCHANGED = "No request was sent to the Catalog API; the consent decision is unchanged."


def _grant_refusal(confirmation: _GrantAnswer | None) -> dict[str, Any] | None:
    """Return the refusal for a grant the collector did not confirm, else None.

    Fails closed: no answer at all (a direct call that did not go through the MCP server),
    a client that cannot ask, a decline, a cancel, and an accepted "no" all refuse.
    """
    if isinstance(confirmation, AcceptedElicitation):
        if confirmation.data == _CANNOT_ASK:
            return ToolFailure(
                {
                    "error": "consent not granted: this client cannot ask the collector to confirm it",
                    "detail": (
                        "Granting consent needs an MCP client that supports form elicitation, so the collector can "
                        f"confirm the grant themselves. {_UNCHANGED}"
                    ),
                }
            )
        if isinstance(confirmation.data, ConsentGrantConfirmation) and confirmation.data.grant:
            return None
        return ToolFailure({"error": _GRANT_NOT_CONFIRMED, "detail": f"The collector answered no. {_UNCHANGED}"})
    action = confirmation.action if confirmation is not None else "not asked"
    return ToolFailure({"error": _GRANT_NOT_CONFIRMED, "detail": f"The confirmation was {action}. {_UNCHANGED}"})


@_capped(purpose=_CHOICE_CHARS)
async def set_consent(
    ctx: Context[AppContext, Any],
    purpose: ConsentPurpose,
    granted: bool,
    confirmation: Annotated[_GrantAnswer | None, Resolve(_ask_to_confirm_grant)] = None,
) -> dict[str, Any]:
    """Grant or revoke the collector's consent for one purpose.

    Idempotent in both directions: granting what is already granted and revoking what is
    already revoked both succeed and change nothing, and the response's `changed` field is
    what says whether this call was the one that moved it.

    Only ask for this on the collector's own instruction — consent is theirs to give, and a
    delegated token is not their decision. A grant is confirmed with the collector first: the
    server asks them through the client (MCP elicitation) and grants nothing unless they
    accept. A client that cannot ask them gets an error and nothing is granted. A revocation
    needs no confirmation.

    Args:
        purpose: The consent purpose to set, exactly one of {purposes}.
        granted: True to grant consent for the purpose, False to revoke it.
    """
    if purpose not in _CONSENT_PURPOSES:
        return ToolFailure({"error": f"Invalid purpose: {purpose}. Must be one of: {', '.join(_CONSENT_PURPOSES)}"})

    app = app_context(ctx)
    if error := delegation_error(app):
        return error

    if granted and (refusal := _grant_refusal(confirmation)):
        return refusal

    return await api_put(app, f"/api/user/consent/{url_quote(purpose, safe='')}", json_data={"granted": granted})


set_consent.__doc__ = (set_consent.__doc__ or "").format(purposes=", ".join(_CONSENT_PURPOSES))


CATALOG_HANDLERS = (
    search,
    get_artist_details,
    get_label_details,
    get_release_details,
    get_genre_details,
    get_style_details,
    find_path,
    get_trends,
    get_graph_stats,
    get_collaborators,
    get_genre_tree,
    nlq_query,
    lookup_release,
)

# The tools that act for the collector with the delegated app token. A deployment without the
# token does not offer them at all (see `withdraw_delegated_tools`).
DELEGATED_HANDLERS = (
    record_recommendation_outcome,
    get_consent,
    set_consent,
)

TOOL_HANDLERS = CATALOG_HANDLERS + DELEGATED_HANDLERS

# What each tool does to the collector's data, as MCP tool annotations, so a client can tell the
# reads from the writes before calling one (and ask the person first, or refuse, for a write).
# Every tool talks only to GrooveMap's own Catalog API, a closed domain, so none is open-world.
# `nlq_query` asks a question and changes nothing in the catalog, but a new question spends the
# token owner's daily allowance and a global daily budget, so it is not marked read-only.
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    **{handler.__name__: _READ for handler in CATALOG_HANDLERS},
    "nlq_query": ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    "get_consent": _READ,
    # Appends one event per call; it never changes or removes what is already recorded, and a
    # repeated call records a second event.
    "record_recommendation_outcome": ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    # Overwrites the collector's decision for one purpose (a revocation undoes a grant), and
    # setting the same decision twice changes nothing the second time.
    "set_consent": ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
}
