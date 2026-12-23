"""Argument policy and Catalog API routing for GrooveMap MCP tools."""

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any
from urllib.parse import quote as url_quote

from common.agent_tools.discovery import validate_media_filter
from common.events import consent_purposes
from common.media import family_ids, medium_ids
from mcp.server.elicitation import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
from mcp.server.mcpserver import Context  # noqa: TC002 -- identifies injected context to the MCP SDK
from mcp.server.mcpserver.resolve import Elicit, Resolve
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from mcp_server.catalog_api import AppContext, api_get, api_post, api_put, app_context, delegation_error
from mcp_server.catalog_api import find_path as api_find_path


_VALID_ENTITY_TYPES = frozenset({"artist", "genre", "label", "style"})
_VALID_SEARCH_TYPES = frozenset({"artist", "label", "master", "release"})
_MEDIA_FAMILIES = family_ids()
_MEDIA_IDS = medium_ids()

# The three alias namespaces the producer's public lookup route can resolve. Kept
# as a literal here rather than sourced from the producer's vendored `common.identifiers`
# vocabulary, which this adapter does not depend on; the promoted contract is the only thing
# tying this set to what the route actually accepts.
_VALID_LOOKUP_PROVIDERS = frozenset({"barcode", "catalog_number", "matrix"})

# The four outcomes a client can report against a recommendation it showed. The published
# event vocabulary also carries `recommendation.shown`, which is the impression itself and
# not an outcome, so this is a narrower set rather than a slice of `event_types()`.
_RECOMMENDATION_OUTCOMES = ("opened", "saved", "dismissed", "hidden")

# The consent vocabulary comes from the runtime rather than a literal here, so this tool and
# the producer's own 422 are answering from the same list.
_CONSENT_PURPOSES = consent_purposes()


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
    return {"error": problem, "detail": "No request was sent to the Catalog API."}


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
# 64-bit integer (19 digits); impression and item ids are UUIDs. Names and queries get room for
# any real title or question without letting a megabyte through.
_ID_CHARS = 20
_CHOICE_CHARS = 32
_TYPES_CHARS = 64
_NAME_CHARS = 500
_SEARCH_QUERY_CHARS = 500
_NLQ_QUERY_CHARS = 2_000
_LOOKUP_VALUE_CHARS = 200
_UUID_CHARS = 64
_FILTER_LIST = _ListCap(items=64, chars=100)
# Values that, as a route segment, are empty or a dot-segment (RFC 3986 section 5.2.4).
_NON_SEGMENTS = frozenset({"", ".", ".."})


def _validate_numeric_id(value: str, name: str) -> dict[str, Any] | None:
    """Return the established MCP error shape when an entity ID is not numeric."""
    if not value.isdigit():
        return {"error": f"Invalid {name}: must be a numeric string (got {value!r})"}
    return None


def _path_segment(value: str, name: str, route: str) -> tuple[str, None] | tuple[None, dict[str, Any]]:
    """Encode a free-text value as one Catalog API route segment, or refuse it.

    The promoted contract declares the producer's `{value}` and `{node_id}` as plain
    segments. The server decodes `%2F` back to `/` before routing, so a value holding a slash
    no longer fits one segment and the route answers 404 — the same reply as a real miss.
    Until the producer carries these values where a slash survives (a `:path` segment or a
    query parameter) and that is promoted here, such a value is refused before any request,
    with an error that says why instead of a false "not found".

    An empty or blank value, `.` or `..` names nothing the catalog holds, and as a segment it
    changes the route itself: an empty segment leaves `/api/node/`, and URL dot-segment
    normalization (in the client, a proxy, or the server once `%2E` is decoded) drops `.` or
    climbs one segment for `..`, sending the request to a different route. Such a value is
    refused before any path is built.
    """
    stripped = value.strip()
    if stripped in _NON_SEGMENTS:
        what = "must not be empty or blank" if not stripped else f"{stripped!r} is a path step, not a name"
        return None, {
            "error": f"Invalid {name}: {what} (got {value!r})",
            "detail": (
                f"The Catalog API route {route} takes {name} as a single path segment, and this value would "
                "drop or climb a segment instead of naming anything, so no request was sent."
            ),
        }
    if "/" in value:
        return None, {
            "error": f"Unsupported {name}: a value containing '/' cannot be looked up yet (got {value!r})",
            "detail": (
                f"The Catalog API route {route} takes {name} as a single path segment, and a '/' cannot travel in one, "
                "so no request was sent. This is not a 'not found' answer: the catalog may well hold this value."
            ),
        }
    return url_quote(value, safe=""), None


@_capped(query=_SEARCH_QUERY_CHARS, types=_TYPES_CHARS, media=_FILTER_LIST, country=_FILTER_LIST)
async def search(
    ctx: Context[AppContext, Any],
    query: str,
    types: str = "artist,label,master,release",
    media: list[str] | None = None,
    country: list[str] | None = None,
    limit: int = 20,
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
        limit: Maximum results to return, clamped to 1-100 (default 20).
    """
    requested = [entity_type.strip().lower() for entity_type in types.split(",") if entity_type.strip()]
    if not requested:
        requested = list(_VALID_SEARCH_TYPES)
    invalid = [entity_type for entity_type in requested if entity_type not in _VALID_SEARCH_TYPES]
    if invalid:
        return {"error": f"Invalid type(s): {', '.join(invalid)}. Valid: {', '.join(_VALID_SEARCH_TYPES)}"}

    params: dict[str, Any] = {
        "q": query,
        "types": ",".join(requested),
        "limit": min(max(limit, 1), 100),
    }
    if media:
        try:
            params["media"] = validate_media_filter(media)
        except ValueError as exc:
            return {"error": f"{exc} Valid families: {', '.join(_MEDIA_FAMILIES)}. Valid medium ids: {', '.join(_MEDIA_IDS)}."}
    # Country is an open vocabulary; catalog-api matches it exactly, so no folding here.
    countries = [value.strip() for value in country or [] if value and value.strip()]
    if countries:
        params["country"] = countries

    return await api_get(app_context(ctx), "/api/search", params)


search.__doc__ = (search.__doc__ or "").format(families=", ".join(_MEDIA_FAMILIES), mediums=", ".join(_MEDIA_IDS))


@_capped(artist_id=_ID_CHARS)
async def get_artist_details(
    ctx: Context[AppContext, Any],
    artist_id: str,
) -> dict[str, Any]:
    """Get detailed information about an artist.

    Returns a JSON object with the artist's name, genres, styles, release count, and group memberships.
    Use 'search' first to find the artist's ID.

    Args:
        artist_id: The Discogs artist ID: digits only, at most 20 characters, as a string. Anything else returns an error.
    """
    if error := _validate_numeric_id(artist_id, "artist_id"):
        return error
    return await api_get(app_context(ctx), f"/api/node/{artist_id}", {"type": "artist"})


@_capped(label_id=_ID_CHARS)
async def get_label_details(
    ctx: Context[AppContext, Any],
    label_id: str,
) -> dict[str, Any]:
    """Get detailed information about a record label.

    Returns a JSON object with the label's name and total release count.
    Use 'search' first to find the label's ID.

    Args:
        label_id: The Discogs label ID: digits only, at most 20 characters, as a string. Anything else returns an error.
    """
    if error := _validate_numeric_id(label_id, "label_id"):
        return error
    return await api_get(app_context(ctx), f"/api/node/{label_id}", {"type": "label"})


@_capped(release_id=_ID_CHARS)
async def get_release_details(
    ctx: Context[AppContext, Any],
    release_id: str,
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
        release_id: The Discogs release ID: digits only, at most 20 characters, as a string. Anything else returns an error.
    """
    if error := _validate_numeric_id(release_id, "release_id"):
        return error
    return await api_get(app_context(ctx), f"/api/node/{release_id}", {"type": "release"})


@_capped(genre_name=_NAME_CHARS)
async def get_genre_details(
    ctx: Context[AppContext, Any],
    genre_name: str,
) -> dict[str, Any]:
    """Get detailed information about a music genre.

    Returns a JSON object with the genre name and the number of artists associated with it.

    Args:
        genre_name: Exact genre name, at most 500 characters (e.g. "Jazz", "Electronic", "Rock"). A name containing
            "/" (such as "Funk / Soul") cannot be sent to the Catalog API route yet and returns
            an error saying so, not a "not found"; 'get_trends' and 'find_path' take names as
            query parameters and do accept it.
    """
    segment, error = _path_segment(genre_name, "genre_name", "/api/node/{node_id}")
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
        style_name: Exact style name, at most 500 characters (e.g. "Acid Jazz", "Ambient", "Punk"). A name containing
            "/" cannot be sent to the Catalog API route yet and returns an error saying so, not
            a "not found"; 'get_trends' and 'find_path' take names as query parameters and do
            accept it.
    """
    segment, error = _path_segment(style_name, "style_name", "/api/node/{node_id}")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/node/{segment}", {"type": "style"})


@_capped(from_name=_NAME_CHARS, from_type=_CHOICE_CHARS, to_name=_NAME_CHARS, to_type=_CHOICE_CHARS)
async def find_path(
    ctx: Context[AppContext, Any],
    from_name: str,
    from_type: str,
    to_name: str,
    to_type: str,
    max_depth: int = 10,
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
        max_depth: Maximum path length to search, clamped to 1-10 (default 10).
    """
    from_type_lower = from_type.lower()
    to_type_lower = to_type.lower()
    if from_type_lower not in _VALID_ENTITY_TYPES:
        return {"error": f"Invalid from_type: {from_type}. Must be one of: {', '.join(sorted(_VALID_ENTITY_TYPES))}"}
    if to_type_lower not in _VALID_ENTITY_TYPES:
        return {"error": f"Invalid to_type: {to_type}. Must be one of: {', '.join(sorted(_VALID_ENTITY_TYPES))}"}

    return await api_find_path(
        app_context(ctx),
        from_name=from_name,
        from_type=from_type_lower,
        to_name=to_name,
        to_type=to_type_lower,
        max_depth=min(max(int(max_depth) if str(max_depth).lstrip("-").isdigit() else 10, 1), 10),
    )


@_capped(name=_NAME_CHARS, entity_type=_CHOICE_CHARS)
async def get_trends(
    ctx: Context[AppContext, Any],
    name: str,
    entity_type: str = "artist",
) -> dict[str, Any]:
    """Get the release timeline for an entity (releases per year).

    Returns a JSON object with the release count for each year. Useful for understanding an
    artist's, label's, genre's or style's activity over time.

    Args:
        name: Exact name of the entity, at most 500 characters.
        entity_type: Type of entity: one of artist, genre, label, style (case-insensitive;
            default "artist").
    """
    entity_type_lower = entity_type.lower()
    if entity_type_lower not in _VALID_ENTITY_TYPES:
        return {"error": f"Invalid type: {entity_type}. Must be artist, genre, label, or style"}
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
    artist_id: str,
    limit: int = 20,
) -> dict[str, Any]:
    """Find artists who collaborate with a given artist through shared releases.

    Returns a JSON object of collaborators ranked by number of shared releases, with temporal
    data showing when collaborations occurred.

    Args:
        artist_id: The Discogs artist ID: digits only, at most 20 characters, as a string. Use 'search' to find it.
        limit: Maximum collaborators to return, clamped to 1-100 (default 20).
    """
    if error := _validate_numeric_id(artist_id, "artist_id"):
        return error
    return await api_get(
        app_context(ctx),
        f"/api/collaborators/{artist_id}",
        {"limit": min(max(limit, 1), 100)},
    )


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

    Args:
        query: The question in plain language, at most 2,000 characters.

    Examples:
    - "Find artists who recorded for both Factory Records and Rough Trade"
    - "What's the most prolific electronic music label?"
    - "How are Kraftwerk and Afrika Bambaataa connected?"
    """
    return await api_post(app_context(ctx), "/api/nlq/query", json_data={"query": query})


@_capped(provider=_CHOICE_CHARS, value=_LOOKUP_VALUE_CHARS)
async def lookup_release(
    ctx: Context[AppContext, Any],
    provider: str,
    value: str,
) -> dict[str, Any]:
    """Resolve a catalogue identifier to the release(s) that carry it.

    This is the lookup a collector does with the record in their hands: the barcode on the
    sleeve, the catalogue number on the label, or the matrix/runout inscription is often the
    only thing they can type. Returns a JSON object with the matching release(s). Use this instead of 'search' when you have one of these
    identifiers rather than a name.

    Public route; no delegated app token required.

    Args:
        provider: The identifier namespace, exactly one of {providers} (lower-case).
        value: The identifier value as read off the release (barcode digits, catalogue
            number, or matrix/runout inscription), exactly as given, at most 200 characters. A value containing "/"
            cannot be sent to the Catalog API route yet and returns an error saying so, not a
            "not found".
    """
    if provider not in _VALID_LOOKUP_PROVIDERS:
        return {"error": f"Invalid provider: {provider}. Must be one of: {', '.join(sorted(_VALID_LOOKUP_PROVIDERS))}"}
    segment, error = _path_segment(value, "value", "/api/lookup/{provider}/{value}")
    if error:
        return error
    return await api_get(app_context(ctx), f"/api/lookup/{provider}/{segment}")


lookup_release.__doc__ = (lookup_release.__doc__ or "").format(providers=", ".join(sorted(_VALID_LOOKUP_PROVIDERS)))


@_capped(impression_id=_UUID_CHARS, item_id=_UUID_CHARS, outcome=_CHOICE_CHARS)
async def record_recommendation_outcome(
    ctx: Context[AppContext, Any],
    impression_id: str,
    item_id: str,
    outcome: str,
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
        return {"error": f"Invalid outcome: {outcome}. Must be one of: {', '.join(_RECOMMENDATION_OUTCOMES)}"}
    for name, value in (("impression_id", impression_id), ("item_id", item_id)):
        if not value.strip():
            return {
                "error": f"Invalid {name}: must not be empty",
                "detail": "Take it from the recommendation being reported on. No event was recorded.",
            }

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
            return {
                "error": "consent not granted: this client cannot ask the collector to confirm it",
                "detail": (
                    "Granting consent needs an MCP client that supports form elicitation, so the collector can "
                    f"confirm the grant themselves. {_UNCHANGED}"
                ),
            }
        if isinstance(confirmation.data, ConsentGrantConfirmation) and confirmation.data.grant:
            return None
        return {"error": _GRANT_NOT_CONFIRMED, "detail": f"The collector answered no. {_UNCHANGED}"}
    action = confirmation.action if confirmation is not None else "not asked"
    return {"error": _GRANT_NOT_CONFIRMED, "detail": f"The confirmation was {action}. {_UNCHANGED}"}


@_capped(purpose=_CHOICE_CHARS)
async def set_consent(
    ctx: Context[AppContext, Any],
    purpose: str,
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
        return {"error": f"Invalid purpose: {purpose}. Must be one of: {', '.join(_CONSENT_PURPOSES)}"}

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
# `nlq_query` is a POST, but it only asks a question: it is a read.
_READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
TOOL_ANNOTATIONS: dict[str, ToolAnnotations] = {
    **{handler.__name__: _READ for handler in CATALOG_HANDLERS},
    "get_consent": _READ,
    # Appends one event per call; it never changes or removes what is already recorded, and a
    # repeated call records a second event.
    "record_recommendation_outcome": ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    # Overwrites the collector's decision for one purpose (a revocation undoes a grant), and
    # setting the same decision twice changes nothing the second time.
    "set_consent": ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False),
}
