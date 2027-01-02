"""CLI transport selection, Streamable HTTP bind settings and bearer token, and dispatch."""

import argparse
import hmac
from collections.abc import Mapping, Sequence  # noqa: TC003 -- keeps the parser's accepted input explicit
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import anyio
import structlog
import uvicorn
from mcp.server import MCPServer  # noqa: TC002 -- run dispatch is intentionally concrete
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.requests import Request  # noqa: TC002 -- inspected by Starlette's router
from starlette.responses import JSONResponse


if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send


Transport = Literal["stdio", "streamable-http"]

HEALTH_PATH = "/health"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

# Host and Origin values every listener accepts, whatever it is bound to: a client on the same
# machine, or on the far side of a published container port, always reaches it as loopback.
LOOPBACK_HOSTS = ("127.0.0.1:*", "localhost:*", "[::1]:*")
LOOPBACK_ORIGINS = ("http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*")


TOKEN_VARIABLE = "MCP_HTTP_TOKEN"  # noqa: S105 -- the variable name, not a credential

logger = structlog.get_logger(__name__)


class HttpSettingsError(ValueError):
    """A Streamable HTTP bind setting in the environment cannot be used."""


def is_loopback(host: str) -> bool:
    """True when ``host`` names only this machine, so nothing off-host can connect to the bind."""
    if host.casefold() == "localhost":
        return True
    try:
        return ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class HttpSettings:
    """Where the Streamable HTTP listener binds, which headers it accepts, and its bearer token."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    # The token never appears in a repr, so neither a log line nor a traceback can carry it.
    token: str | None = field(default=None, repr=False)

    def transport_security(self) -> TransportSecuritySettings:
        """Keep DNS rebinding protection on for every bind, loopback names always allowed.

        The SDK enables the protection only for a loopback bind and drops it entirely for any
        other address. Passing explicit settings keeps it on when the listener is bound to
        ``0.0.0.0`` in a container: a browser page cannot drive the listener through a
        rebound DNS name or a foreign Origin, and a reverse proxy works once its public name
        is listed.

        This is not access control. Any client that reaches the port can send an allowed Host
        header, and the listener itself authenticates nobody, so a non-loopback bind belongs
        behind authenticated ingress or network policy (see ``docs/security.md``).
        """
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[*LOOPBACK_HOSTS, *self.allowed_hosts],
            allowed_origins=[*LOOPBACK_ORIGINS, *self.allowed_origins],
        )


def _split_list(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ()
    return tuple(entry.strip() for entry in value.split(",") if entry.strip())


def _read_token(environ: Mapping[str, str]) -> str | None:
    """Read ``MCP_HTTP_TOKEN`` the way ``common.config.get_secret`` reads every secret.

    ``MCP_HTTP_TOKEN_FILE``, when set, wins and its content is stripped; otherwise the plain
    variable is used. A token file that cannot be read or holds only whitespace is refused, so
    a mounted-but-empty secret never quietly turns authentication off. Errors name the
    variable and the path, never the content.
    """
    file_variable = f"{TOKEN_VARIABLE}_FILE"
    file_path = environ.get(file_variable, "").strip()
    if file_path:
        try:
            token = Path(file_path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as error:
            raise HttpSettingsError(f"cannot read {file_variable} {file_path!r}: {type(error).__name__}") from None
        if not token:
            raise HttpSettingsError(f"{file_variable} {file_path!r} is empty")
        return token
    return environ.get(TOKEN_VARIABLE, "").strip() or None


def http_settings_from_env(environ: Mapping[str, str]) -> HttpSettings:
    """Read the Streamable HTTP settings, refusing any that cannot be served safely.

    A bind that other machines can reach must carry a bearer token: without one the server
    would hand every tool to anyone who can open a connection, so startup stops instead.
    """
    host = environ.get("MCP_HOST", "").strip() or DEFAULT_HOST
    raw_port = environ.get("MCP_PORT", "").strip()
    if raw_port:
        if not raw_port.isdigit() or not 1 <= int(raw_port) <= 65535:
            raise HttpSettingsError(f"MCP_PORT must be a TCP port from 1 to 65535, got {raw_port!r}")
        port = int(raw_port)
    else:
        port = DEFAULT_PORT
    token = _read_token(environ)
    if token is None and not is_loopback(host):
        raise HttpSettingsError(
            f"MCP_HOST={host} accepts connections from other machines, so {TOKEN_VARIABLE} or "
            f"{TOKEN_VARIABLE}_FILE must supply a bearer token; refusing to start without one"
        )
    return HttpSettings(
        host=host,
        port=port,
        allowed_hosts=_split_list(environ.get("MCP_ALLOWED_HOSTS")),
        allowed_origins=_split_list(environ.get("MCP_ALLOWED_ORIGINS")),
        token=token,
    )


class BearerTokenMiddleware:
    """Refuse every HTTP request without ``Authorization: Bearer <token>``, except ``GET /health``.

    The comparison runs in constant time over the encoded token, so response timing does not
    reveal how much of a guess was right. A refusal is ``401`` with ``WWW-Authenticate: Bearer``
    and names neither the expected nor the presented value.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self._expected = token.encode("utf-8")

    def _authorized(self, scope: Scope) -> bool:
        scheme, _, presented = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.casefold() != "bearer":
            return False
        return hmac.compare_digest(presented.strip().encode("utf-8"), self._expected)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if (scope["method"] == "GET" and scope["path"] == HEALTH_PATH) or self._authorized(scope):
            await self.app(scope, receive, send)
            return
        response = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)


def build_http_app(server: MCPServer, settings: HttpSettings) -> ASGIApp:
    """Build the SDK's Streamable HTTP app, behind the bearer token when one is configured."""
    app: ASGIApp = server.streamable_http_app(host=settings.host, transport_security=settings.transport_security())
    if settings.token is not None:
        app = BearerTokenMiddleware(app, settings.token)
    return app


async def health(_request: Request) -> JSONResponse:
    """Report that the adapter process is up and serving HTTP; the Catalog API is not called."""
    return JSONResponse({"status": "healthy", "service": "mcp-server"})


def register_health_route(server: MCPServer) -> None:
    """Serve ``GET /health`` beside ``/mcp`` so an orchestrator has something to probe.

    Custom routes sit outside the MCP endpoint's Host and Origin checks, so a probe that
    addresses the container by its own IP is answered too.
    """
    server.custom_route(HEALTH_PATH, methods=["GET"], include_in_schema=False)(health)


TRANSPORTS: tuple[Transport, ...] = ("stdio", "streamable-http")

_HELP_EPILOG = f"""\
environment (Streamable HTTP listener only):
  MCP_HOST                 address to bind (default {DEFAULT_HOST}); a non-loopback address needs a token
  MCP_PORT                 TCP port, 1-65535 (default {DEFAULT_PORT})
  MCP_ALLOWED_HOSTS        comma-separated extra Host values to accept
  MCP_ALLOWED_ORIGINS      comma-separated extra Origin values to accept
  {TOKEN_VARIABLE}            bearer token every request except GET /health must present
  {TOKEN_VARIABLE}_FILE       file holding that token (wins over {TOKEN_VARIABLE})

environment (all transports):
  API_BASE_URL             Catalog API base URL the tools call
  GROOVEMAP_CATALOG_APP_TOKEN  token that signs nlq_query; with the setting below it also offers get_consent, set_consent
                           and record_recommendation_outcome
  GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS  on, to offer those three tools (needs the token); unset or off withholds them
  GROOVEMAP_MCP_MAX_RESULT_BYTES  most bytes one tool result may send (default 262144)
  GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT  seconds to wait for the telemetry flush at exit

The transport is chosen only by --transport; there is no environment variable for it.
"""


def build_parser(version: str) -> argparse.ArgumentParser:
    """Build the command-line parser; ``--help`` and ``--version`` print to stdout and exit 0."""
    parser = argparse.ArgumentParser(
        prog="groovemap-mcp",
        description="GrooveMap MCP server. Serves MCP over stdio unless --transport says otherwise.",
        epilog=_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-t", "--transport", choices=TRANSPORTS, default="stdio", help="transport to serve (default: %(default)s)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {version}")
    return parser


def select_transport(arguments: Sequence[str], version: str = "unknown") -> Transport:
    """Parse the command line. A bad option or transport exits 2 with usage on stderr."""
    selected: Transport = build_parser(version).parse_args(arguments).transport
    return selected


def run_transport(server: MCPServer, transport: Transport, settings: HttpSettings | None = None) -> None:
    """Run the validated transport.

    ``stdio`` goes straight to the SDK. Streamable HTTP is served the way the SDK's own
    ``run()`` serves it (its app under uvicorn at the server's log level), with the app wrapped
    in the bearer-token check first, which ``run()`` has no hook for.
    """
    if transport == "streamable-http":
        settings = settings or HttpSettings()
        logger.info(
            "🌐 Streamable HTTP listener starting",
            host=settings.host,
            port=settings.port,
            bearer_token_required=settings.token is not None,
        )
        # log_config=None leaves uvicorn's loggers to propagate to the root handler that
        # `configure_logging` installed: the server's one format, on stderr. Its own dictConfig
        # would add a second format and write access lines to stdout.
        config = uvicorn.Config(
            build_http_app(server, settings),
            host=settings.host,
            port=settings.port,
            log_level=server.settings.log_level.lower(),
            log_config=None,
        )
        anyio.run(uvicorn.Server(config).serve)
    else:
        server.run(transport="stdio")
