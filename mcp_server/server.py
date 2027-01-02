"""Compose the GrooveMap MCP server, its runtime resources, and transport."""

import asyncio
import sys
from collections.abc import AsyncIterator  # noqa: TC003 -- inspected by the MCP SDK
from contextlib import asynccontextmanager, suppress
from os import environ, getenv
from typing import TYPE_CHECKING

import httpx
import structlog
from common import instrument_httpx, setup_telemetry, shutdown_telemetry, start_event_loop_monitor

from mcp_server import __version__
from mcp_server.catalog_api import (
    DELEGATED_TOOLS_SETTING,
    AppContext,
    BaseUrlError,
    SettingError,
    delegated_tools_choice,
    max_result_bytes_choice,
    normalize_base_url,
    probe_catalog_api,
    redact_url,
)
from mcp_server.log_format import configure_logging, quiet_http_client_logs
from mcp_server.registration import GrooveMapServer, register_tools, withdraw_delegated_tools
from mcp_server.telemetry_exit import flush_telemetry_on_exit, shutdown_timeout_from_env
from mcp_server.transport import HttpSettingsError, http_settings_from_env, register_health_route, run_transport, select_transport


if TYPE_CHECKING:
    from mcp.server import MCPServer

__all__ = [
    "AppContext",
    "app_lifespan",
    "find_path",
    "get_artist_details",
    "get_collaborators",
    "get_consent",
    "get_genre_details",
    "get_genre_tree",
    "get_graph_stats",
    "get_label_details",
    "get_release_details",
    "get_style_details",
    "get_trends",
    "lookup_release",
    "main",
    "mcp",
    "nlq_query",
    "record_recommendation_outcome",
    "search",
    "set_consent",
]

logger = structlog.get_logger(__name__)


@asynccontextmanager
async def app_lifespan(server: MCPServer) -> AsyncIterator[AppContext]:
    """Create and instrument the concrete Catalog API client for one server run.

    The delegated app token is read here and only here. Reading it once at startup is what
    makes it a deployment setting rather than something an agent can supply: no tool takes
    it as an argument, and a tool cannot reach the environment through the lifespan state.
    Without it, or with it but without GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on (the token then
    signs NLQ questions only), the delegated tools are withdrawn before the server answers any request, so
    the server advertises only the catalog tools it can actually run. Its presence is
    logged; its value never is. The base URL is logged with any credentials it carries
    (userinfo) masked. A value that cannot be used (no scheme, a query, userinfo beside an app token) stops startup.
    """
    app_token = getenv("GROOVEMAP_CATALOG_APP_TOKEN") or None
    delegated_tools = delegated_tools_choice(getenv(DELEGATED_TOOLS_SETTING), token_configured=app_token is not None)
    base_url = normalize_base_url(getenv("API_BASE_URL", "http://localhost:8004"), delegated=app_token is not None)
    max_result_bytes = max_result_bytes_choice(getenv("GROOVEMAP_MCP_MAX_RESULT_BYTES"))
    quiet_http_client_logs()
    if not delegated_tools:
        withdraw_delegated_tools(server)
        # An explicit `off` is a choice, not an oversight, so only an unset setting gets the notice.
        if app_token is not None and not (getenv(DELEGATED_TOOLS_SETTING) or "").strip():
            logger.warning(
                "Withheld get_consent, set_consent and record_recommendation_outcome: the app token signs nlq_query only. "
                f"Set {DELEGATED_TOOLS_SETTING}=on to offer them."
            )
    async with httpx.AsyncClient(timeout=30.0) as client:
        instrument_httpx(client)
        start_event_loop_monitor()
        logger.info(
            "🚀 MCP server ready", api_base_url=redact_url(base_url), delegation_configured=app_token is not None, delegated_tools=delegated_tools
        )
        app = AppContext(client=client, base_url=base_url, app_token=app_token, delegated_tools=delegated_tools, max_result_bytes=max_result_bytes)
        # In the background, so a Catalog API that hangs never delays the first `initialize`.
        probe = asyncio.create_task(probe_catalog_api(app))
        try:
            yield app
        finally:
            probe.cancel()
            with suppress(asyncio.CancelledError):
                await probe
        logger.info("👋 MCP server shut down")


mcp = GrooveMapServer(
    "GrooveMap",
    lifespan=app_lifespan,
    instructions=(
        "Music knowledge graph server. Use 'search' to find entities, "
        "'get_*_details' for deep info, 'find_path' for connections, "
        "'get_trends' for timelines, 'get_graph_stats' for an overview, "
        "'get_collaborators' for artist collaboration networks, "
        "'nlq_query' to ask a multi-entity question in plain language, "
        "'get_genre_tree' for the full genre/style hierarchy, and 'lookup_release' to "
        "resolve a barcode, catalogue number, or matrix inscription straight off a record. "
        "When the deployment configures delegation, 'record_recommendation_outcome' reports "
        "what the collector did with a recommendation, and 'get_consent' and 'set_consent' "
        "read and change their consent decisions."
    ),
)

(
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
    record_recommendation_outcome,
    get_consent,
    set_consent,
) = register_tools(mcp)
register_health_route(mcp)


def main() -> None:
    """Run the configured MCP transport, with telemetry bracketing its lifecycle."""
    transport = select_transport(sys.argv[1:], __version__)
    settings = None
    if transport == "streamable-http":
        try:
            settings = http_settings_from_env(environ)
        except HttpSettingsError as error:
            sys.exit(f"groovemap-mcp: {error}")
    try:
        normalize_base_url(environ.get("API_BASE_URL", "http://localhost:8004"), delegated=bool(environ.get("GROOVEMAP_CATALOG_APP_TOKEN")))
        delegated_tools_choice(environ.get(DELEGATED_TOOLS_SETTING), token_configured=bool(environ.get("GROOVEMAP_CATALOG_APP_TOKEN")))
        max_result_bytes_choice(environ.get("GROOVEMAP_MCP_MAX_RESULT_BYTES"))
    except (BaseUrlError, SettingError) as error:
        sys.exit(f"groovemap-mcp: {error}")
    shutdown_timeout_s = shutdown_timeout_from_env(environ)
    configure_logging()
    setup_telemetry("mcp-server")
    try:
        run_transport(mcp, transport, settings)
    finally:
        # Bounded: a collector that is down must not hold a finished session open.
        flush_telemetry_on_exit(shutdown_telemetry, shutdown_timeout_s)


if __name__ == "__main__":
    main()
