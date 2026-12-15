"""Catalog API adaptation for MCP tool handlers."""

import json
import re
from dataclasses import dataclass
from typing import Any

import httpx
import structlog
from mcp.server.mcpserver import Context  # noqa: TC002 -- shared with runtime-inspected tool annotations


# Keep the historical logger identity while moving the HTTP boundary out of server.py.
logger = structlog.get_logger("mcp_server.server")

# The delegated routes, and only these: the activity outcome route and the two consent
# routes. A pattern rather than a prefix so the authorization header cannot widen to a
# neighbouring path, and anchored with `^` so check-contracts.py's scan for `/api/` string
# literals does not read it as a route this adapter calls.
_DELEGATED_ROUTES = re.compile(r"^/api/(activity/events|user/consent(/[^/]+)?)$")

# The error a delegated tool returns instead of calling the API when no token is configured.
DELEGATION_NOT_CONFIGURED = "delegation not configured"

# The most this server reads from one Catalog API reply, counted after content decoding. The
# largest promoted replies (the whole genre tree, a 100-result search page, a release with its
# media and company blocks) are tens of kilobytes, so 1 MiB is ample headroom while keeping a
# runaway reply out of memory and out of an agent's context window.
MAX_RESPONSE_BYTES = 1_048_576


@dataclass
class AppContext:
    """Lifespan state shared by registered tools."""

    client: httpx.AsyncClient
    base_url: str  # nosemgrep: path-traversal — configured by the operator, not a tool argument
    app_token: str | None = None  # nosemgrep: hardcoded-credential — read from the environment at lifespan start


def app_context(ctx: Context[AppContext, Any]) -> AppContext:
    """Read the typed lifespan state injected by the MCP SDK."""
    return ctx.request_context.lifespan_context


def delegation_error(app: AppContext) -> dict[str, Any] | None:
    """Return the refusal a delegated tool owes when no app token is configured, else None.

    Answering from here is what keeps an unconfigured deployment from sending a request the
    route would only reject, and it names the setting rather than any value it might hold.
    A fresh mapping per call, so a caller that mutates the result cannot change the next one.
    """
    if app.app_token:
        return None
    return {
        "error": DELEGATION_NOT_CONFIGURED,
        "detail": (
            "This tool acts for a collector and needs a delegated Catalog API app token. "
            "Set GROOVEMAP_CATALOG_APP_TOKEN in the server's environment and restart the server."
        ),
    }


def _auth(app: AppContext, path: str) -> dict[str, Any]:
    """Return the request keywords carrying the bearer header, for a delegated route only.

    A public route gets an empty mapping, so its request goes out exactly as it did before
    delegation existed.
    """
    if app.app_token and _DELEGATED_ROUTES.fullmatch(path):
        return {"headers": {"Authorization": f"Bearer {app.app_token}"}}
    return {}


class ResponseTooLargeError(Exception):
    """A Catalog API reply grew past `MAX_RESPONSE_BYTES` and was abandoned unread."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"response exceeded the {limit:,}-byte limit")
        self.limit = limit


async def _read_bounded(response: httpx.Response, limit: int) -> bytes:
    """Read a streamed reply's decoded body, stopping as soon as it passes `limit` bytes.

    A declared `Content-Length` over the limit is refused before any of the body is read. The
    count is taken over decoded bytes, so a small compressed reply that inflates past the
    limit is stopped too.
    """
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise ResponseTooLargeError(limit)
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > limit:
            raise ResponseTooLargeError(limit)
    return bytes(body)


async def _call(app: AppContext, method: str, path: str, **request: Any) -> dict[str, Any]:
    """Send one promoted Catalog API request and preserve the established JSON/error mapping.

    Each verb helper passes its own request keywords, and the per-route authorization
    decision is made in exactly one place. The reply is streamed and read only up to
    `MAX_RESPONSE_BYTES`; a longer one is abandoned with an error naming the limit, so an
    oversized reply is never held in memory or forwarded to the client. HTTP-status failures
    report only the URL and status. Other failures preserve the exception representation in
    logs and its message in the response; this boundary does not sanitize those messages.
    """
    url = f"{app.base_url}{path}"
    try:
        async with app.client.stream(method, url, **request, **_auth(app, path)) as response:
            response.raise_for_status()
            body = await _read_bounded(response, MAX_RESPONSE_BYTES)
        return json.loads(body)  # type: ignore[no-any-return]
    except httpx.HTTPStatusError as exc:
        logger.error("API HTTP error", url=url, status=exc.response.status_code)
        return {"error": f"API returned HTTP {exc.response.status_code}", "url": url}
    except ResponseTooLargeError as exc:
        logger.error("API response too large", url=url, limit_bytes=exc.limit)
        return {
            "error": f"API response exceeded the {exc.limit:,}-byte limit",
            "detail": (
                f"The Catalog API reply was larger than the {exc.limit:,} bytes this server reads from one request, "
                "so it was abandoned and nothing from it was returned. Narrow the request if the tool allows it."
            ),
            "url": url,
        }
    except Exception as exc:
        logger.error("API request failed", url=url, error=repr(exc))
        return {"error": f"API request failed: {exc}", "url": url}


async def api_get(app: AppContext, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a promoted Catalog API GET route and preserve its JSON/error mapping."""
    return await _call(app, "GET", path, params=params)


async def api_post(app: AppContext, path: str, json_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a promoted Catalog API POST route and preserve its JSON/error mapping."""
    return await _call(app, "POST", path, json=json_data)


async def api_put(app: AppContext, path: str, json_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a promoted Catalog API PUT route and preserve its JSON/error mapping."""
    return await _call(app, "PUT", path, json=json_data)


async def find_path(app: AppContext, **kwargs: Any) -> dict[str, Any]:
    """Run the shared path policy with Catalog API-backed resolvers."""
    import common.agent_tools as agent_tools  # noqa: PLC0415

    async def resolve_name(_driver: Any, name: str, _entity_type: str) -> dict[str, Any] | None:
        return {"id": name}

    async def find_shortest_path_fn(**params: Any) -> dict[str, Any] | None:
        return await api_get(  # nosemgrep: ssrf — callers validate entity types against a closed set
            app,
            "/api/path",
            {
                "from_name": params.get("from_id", ""),
                "from_type": params.get("from_type", ""),
                "to_name": params.get("to_id", ""),
                "to_type": params.get("to_type", ""),
                "max_depth": params.get("max_depth", 10),
            },
        )

    return await agent_tools.find_path(
        driver=None,
        resolve_name=resolve_name,
        find_shortest_path_fn=find_shortest_path_fn,
        **kwargs,
    )
