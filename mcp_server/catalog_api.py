"""Catalog API adaptation for MCP tool handlers."""

import json
import re
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import structlog
from mcp.server.mcpserver import Context  # noqa: TC002 -- shared with runtime-inspected tool annotations

from mcp_server.failure import ToolFailure


if TYPE_CHECKING:
    from collections.abc import Iterable


# Keep the historical logger identity while moving the HTTP boundary out of server.py.
logger = structlog.get_logger("mcp_server.server")

# The delegated routes, and only these: the activity outcome route and the two consent
# routes. A pattern rather than a prefix so the authorization header cannot widen to a
# neighbouring path, and anchored with `^` so check-contracts.py's scan for `/api/` string
# literals does not read it as a route this adapter calls.
_DELEGATED_ROUTES = re.compile(r"^/api/(activity/events|user/consent(/[^/]+)?)$")

# The natural language route. Catalog API runs an uncached question only for a caller holding an
# app token with the `nlq:query` scope, counted against the token owner's daily allowance and the
# global daily budget. Without a token the route still answers from the public cache.
_NLQ_ROUTE = "/api/nlq/query"

# Why `find_path` reports `found: false`. The route answers `{"found": false, "length": null, "path": []}` only for two
# entities it resolved and searched; an unknown name is its own 404 and stays a failure.
NO_PATH_REASON = "The two entities are not connected within max_depth. A larger max_depth (at most 10) may find a path."

# The error a delegated tool returns instead of calling the API when no token is configured.
DELEGATION_NOT_CONFIGURED = "delegation not configured"

# The most this server reads from one Catalog API reply, counted after content decoding. The
# largest promoted replies (the whole genre tree, a 100-result search page, a release with its
# media and company blocks) are tens of kilobytes, so 1 MiB is ample headroom while keeping a
# runaway reply out of memory and out of an agent's context window.
MAX_RESPONSE_BYTES = 1_048_576

# The most one tool result may be, counted on the compact JSON text that is actually sent to the
# client. A client hands the text to a model, so the limit is sized for a context window (about
# 65,000 tokens), not for memory. GROOVEMAP_MCP_MAX_RESULT_BYTES changes it.
DEFAULT_MAX_RESULT_BYTES = 262_144
MAX_RESULT_BYTES_SETTING = "GROOVEMAP_MCP_MAX_RESULT_BYTES"


# A query parameter whose name looks like it carries a credential. Its value is masked
# wherever the configured base URL is logged.
_SECRET_PARAM = re.compile(r"token|key|secret|passw|auth|sig|credential", re.IGNORECASE)

# What a masked credential reads as.
REDACTED = "***"

# What the configured base URL reads as when it is masked out of exception text.
BASE_URL_PLACEHOLDER = "<API_BASE_URL>"


def redact_url(url: str) -> str:
    """Return `url` with credentials masked, for logging the configured Catalog API base URL.

    `API_BASE_URL` may carry `user:password@` userinfo or a token query parameter, and
    neither belongs in a log. The username and password are each replaced by `***`, as is
    the value of any query parameter whose name looks like a credential (`token`, `api_key`,
    `secret`, `password`, `auth`, `sig`, ...). Scheme, host, port, and path are kept so an
    operator can still see where the server is pointed. A value that does not parse as a URL
    is not echoed at all.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "<unparseable URL>"
    netloc = parts.netloc
    if parts.username is not None or parts.password is not None:
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        userinfo = REDACTED if parts.password is None else f"{REDACTED}:{REDACTED}"
        netloc = f"{userinfo}@{host}" + (f":{port}" if port is not None else "")
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if any(_SECRET_PARAM.search(name) for name, _ in pairs):
            query = urlencode([(name, REDACTED if _SECRET_PARAM.search(name) else value) for name, value in pairs], safe="*")
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


class BaseUrlError(ValueError):
    """`API_BASE_URL` cannot be used as the Catalog API address; the message names the problem."""


def normalize_base_url(raw: str, *, delegated: bool = False) -> str:
    """Check `API_BASE_URL` once and return the address every route is joined to.

    The result is scheme, optional `user:password@`, host, port and any path prefix (a reverse
    proxy mount), with trailing slashes removed so `base_url + route` is a single-slash join.
    A value is refused, with a message that names the problem and never prints the value, when it
    has no `http://` or `https://` scheme or no host, carries a `?query` or `#fragment` (neither
    can be joined to a route, and a credential in a query would reach every request URL and
    trace), or, when `delegated` (an app token is configured), carries `user:password@`: the HTTP
    client turns userinfo into a Basic header that replaces the token's Bearer header.
    """
    value = raw.strip()
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 -- raises ValueError for a port that is not a number
    except ValueError:
        msg = "API_BASE_URL is not a valid URL; use http://host:port or https://host:port"
        raise BaseUrlError(msg) from None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = "API_BASE_URL must start with http:// or https:// and name a host, for example http://localhost:8004"
        raise BaseUrlError(msg)
    if parts.query or parts.fragment:
        msg = (
            "API_BASE_URL must not contain a ?query or #fragment: neither can be joined to a route, and a credential in a query "
            "would be sent in clear in every request URL. Remove it; a credential for the Catalog API can go in user:password@ (not while GROOVEMAP_CATALOG_APP_TOKEN is set)"
        )
        raise BaseUrlError(msg)
    if delegated and (parts.username is not None or parts.password is not None):
        msg = (
            "API_BASE_URL carries user:password@ while GROOVEMAP_CATALOG_APP_TOKEN is set: the HTTP client would send the URL's "
            "Basic credentials in place of the app token's Bearer header, so the delegated tools would fail. "
            "Use an address without userinfo, or unset the app token"
        )
        raise BaseUrlError(msg)
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def _mask_base_url(text: str, app: AppContext) -> str:
    """Return `text` with every occurrence of the configured base URL replaced by a placeholder."""
    return text.replace(app.base_url, BASE_URL_PLACEHOLDER) if app.base_url else text


@dataclass
class AppContext:
    """Lifespan state shared by registered tools."""

    client: httpx.AsyncClient
    base_url: str = dc_field(repr=False)  # nosemgrep: path-traversal — configured by the operator, not a tool argument
    app_token: str | None = dc_field(default=None, repr=False)  # nosemgrep: hardcoded-credential — read from the environment at lifespan start
    delegated_tools: bool = True  # False: the token signs NLQ questions only, and the three delegated tools are not offered
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES  # the most one tool result may send to the client, as compact JSON text


def app_context(ctx: Context[AppContext, Any]) -> AppContext:
    """Read the typed lifespan state injected by the MCP SDK."""
    return ctx.request_context.lifespan_context


def delegation_error(app: AppContext) -> dict[str, Any] | None:
    """Return the refusal a delegated tool owes when no app token is configured, else None.

    Answering from here is what keeps an unconfigured deployment from sending a request the
    route would only reject, and it names the setting rather than any value it might hold.
    A fresh mapping per call, so a caller that mutates the result cannot change the next one.
    """
    if app.app_token and app.delegated_tools:
        return None
    if app.app_token:
        return ToolFailure(
            {
                "error": DELEGATION_NOT_CONFIGURED,
                "detail": (
                    "This tool acts for a collector and this server's app token signs natural-language questions only. "
                    "Set GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on in the server's environment and restart the server to use it."
                ),
            }
        )
    return ToolFailure(
        {
            "error": DELEGATION_NOT_CONFIGURED,
            "detail": (
                "This tool acts for a collector and needs a delegated Catalog API app token. "
                "Set GROOVEMAP_CATALOG_APP_TOKEN in the server's environment and restart the server."
            ),
        }
    )


DELEGATED_TOOLS_SETTING = "GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS"
_SWITCH_ON = frozenset({"1", "true", "yes", "on"})
_SWITCH_OFF = frozenset({"", "0", "false", "no", "off"})


_MIN_RESULT_BYTES = 1_024


class SettingError(Exception):
    """An operator setting that cannot be used; the message names the setting, never a value."""


def delegated_tools_choice(raw: str | None, *, token_configured: bool) -> bool:
    """Read GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS: off unless the operator turns the three delegated tools on.

    The app token alone signs `nlq_query` only. The consent and outcome tools, which read and
    write the token owner's private data, need this explicit choice as well. An unknown value is
    refused rather than guessed, and so is `on` without a token, which could offer tools that
    can only refuse. The value is not echoed.
    """
    value = (raw or "").strip().lower()
    if value in _SWITCH_OFF:
        return False
    if value not in _SWITCH_ON:
        msg = f"{DELEGATED_TOOLS_SETTING} must be one of on, off, true, false, 1 or 0 (or unset)"
        raise SettingError(msg)
    if not token_configured:
        msg = f"{DELEGATED_TOOLS_SETTING} is on but GROOVEMAP_CATALOG_APP_TOKEN is not set: the delegated tools need the token"
        raise SettingError(msg)
    return True


def max_result_bytes_choice(raw: str | None) -> int:
    """Read GROOVEMAP_MCP_MAX_RESULT_BYTES: a whole number of bytes from 1,024 up, else the default.

    An unusable value is refused rather than guessed, and is not echoed.
    """
    text = (raw or "").strip()
    if not text:
        return DEFAULT_MAX_RESULT_BYTES
    if not (text.isascii() and text.isdigit()) or int(text) < _MIN_RESULT_BYTES:
        msg = f"{MAX_RESULT_BYTES_SETTING} must be a whole number of bytes of at least {_MIN_RESULT_BYTES:,} (or unset)"
        raise SettingError(msg)
    return int(text)


def _auth(app: AppContext, path: str, *, anonymous: bool = False) -> dict[str, Any]:
    """Return the request keywords carrying the bearer header, for a delegated route or the NLQ route.

    A public route gets an empty mapping, so its request goes out exactly as it did before
    delegation existed.
    """
    if app.app_token and not anonymous and (_DELEGATED_ROUTES.fullmatch(path) or path == _NLQ_ROUTE):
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


# The most of the producer's own error text a 4xx failure carries back to the agent, in
# characters. FastAPI validation errors and the producer's `{"error": ...}` replies are a
# sentence or two; the cap keeps a pathological reply from flooding an agent's context.
MAX_REASON_CHARS = 500

# The most this server reads of a failed reply while looking for that text. An error reply is
# a few hundred bytes; one larger than this is reported by its status alone.
MAX_ERROR_BODY_BYTES = 65_536

# What each httpx timeout means, in words an agent can act on, and the `httpx.Timeout` field
# that sets its limit.
_TIMEOUT_CAUSES: tuple[tuple[type[httpx.TimeoutException], str, str], ...] = (
    (httpx.ConnectTimeout, "connect", "could not connect to the Catalog API"),
    (httpx.ReadTimeout, "read", "the Catalog API sent no reply"),
    (httpx.WriteTimeout, "write", "the request could not be sent to the Catalog API"),
    (httpx.PoolTimeout, "pool", "no connection to the Catalog API became free"),
)


def _cap(text: str, limit: int) -> str:
    """Return `text` cut to at most `limit` characters, marking a cut with an ellipsis."""
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _reason_text(value: object) -> str | None:
    """Turn one `error` or `detail` value from a producer reply into plain text, if it has any.

    A string is used as it is. A list is FastAPI's validation-error shape
    (`[{"loc": ["query", "q"], "msg": "..."}]`), rendered as `q: ...` per entry.
    """
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict) and isinstance(item.get("msg"), str):
                loc = item.get("loc")
                field = loc[-1] if isinstance(loc, list) and loc else None
                parts.append(f"{field}: {item['msg']}" if field is not None else item["msg"])
        return "; ".join(parts) or None
    return None


def _producer_reason(body: bytes, app: AppContext | None = None) -> str | None:
    """Return the producer's own `error` (else `detail`) text from a failed reply, length-capped."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    for key in ("error", "detail"):
        if reason := _reason_text(data.get(key)):
            # Masked before it is cut, so a credential straddling the limit cannot survive as a fragment.
            return _cap(_mask_base_url(reason, app) if app else reason, MAX_REASON_CHARS)
    return None


async def _status_error(app: AppContext, response: httpx.Response, route: str) -> dict[str, Any]:
    """Map a non-2xx reply to an error naming the status and, for a 4xx, the producer's reason.

    A 4xx is the caller's request being refused (a missing artist, a query too short), so the
    producer's text is what tells the agent what to change. A 5xx body is the producer's
    internal state and is not forwarded. Reading the reason is best-effort: a body that cannot
    be read, or is too large, leaves the status on its own.
    """
    status = response.status_code
    reason = None
    if 400 <= status < 500:
        try:
            reason = _producer_reason(await _read_bounded(response, MAX_ERROR_BODY_BYTES), app)
        except httpx.HTTPError, ResponseTooLargeError:
            reason = None
    logger.error("API HTTP error", route=route, status=status, reason=reason)
    if route == _NLQ_ROUTE and (status == 401 or (status == 429 and _nlq_limit_name(reason))):
        return _nlq_refusal(app, response, route, status, reason)
    message = f"API returned HTTP {status}"
    return ToolFailure({"error": f"{message}: {reason}" if reason else message, "status": status, "route": route})


NLQ_SIGN_IN_REQUIRED = "sign-in required"
NLQ_DAILY_LIMIT = "daily question limit reached"
NLQ_RATE_LIMIT = "too many questions in a short time, try again shortly"

_DAILY_WORDS = re.compile(r"allowance|budget|daily|today", re.IGNORECASE)
_RATE_WORDS = re.compile(r"rate limit", re.IGNORECASE)


def _nlq_limit_name(reason: str | None) -> str | None:
    """Name a 429 from the natural language route, or None when its reason is not one we recognise.

    Catalog API refuses with a per-minute rate limit (slowapi: "Rate limit exceeded: 10 per 1
    minute") and with a daily allowance or global daily budget. Anything else is not claimed to be either.
    """
    if reason and _RATE_WORDS.search(reason):
        return NLQ_RATE_LIMIT
    if reason and _DAILY_WORDS.search(reason):
        return NLQ_DAILY_LIMIT
    return None


def _nlq_refusal(app: AppContext, response: httpx.Response, route: str, status: int, reason: str | None) -> dict[str, Any]:
    """Name why Catalog API refused a natural language question, and what the operator can do.

    A 401 is a refusal of a question that is not in the public cache, after `api_post` has
    already retried it without a credential: no app token is configured, or the configured
    one is revoked or lacks the `nlq:query` scope. A 429 is the per-minute rate limit, or a
    daily allowance or the global daily budget; `Retry-After` says how long until it resets.
    """
    if status == 401:
        if app.app_token:
            error = f"{NLQ_SIGN_IN_REQUIRED}: Catalog API refused the configured GROOVEMAP_CATALOG_APP_TOKEN (revoked or without the nlq:query scope)"
            detail = (
                "Replace GROOVEMAP_CATALOG_APP_TOKEN with an active app token that has the nlq:query scope "
                "and restart the server. Questions already answered in the public cache work without one."
            )
        else:
            error = f"{NLQ_SIGN_IN_REQUIRED}: no GROOVEMAP_CATALOG_APP_TOKEN is configured, and this question is not in the public cache"
            detail = (
                "Set GROOVEMAP_CATALOG_APP_TOKEN to an app token that has the nlq:query scope in the server's "
                "environment and restart the server. Questions already answered in the public cache work without one."
            )
        return ToolFailure({"error": error, "detail": detail, "status": status, "route": route})
    name = _nlq_limit_name(reason)
    result = ToolFailure({"error": f"{name}: {reason}", "status": status, "route": route})
    retry_after = response.headers.get("retry-after", "")
    if retry_after.isdigit():
        result["retry_after_seconds"] = int(retry_after)
    return result


def _timeout_cause(app: AppContext, exc: httpx.TimeoutException) -> str:
    """Say which part of the request ran out of time, and the limit when the client knows it."""
    for kind, field, cause in _TIMEOUT_CAUSES:
        if isinstance(exc, kind):
            timeout = app.client.timeout
            seconds = getattr(timeout, field, None) if isinstance(timeout, httpx.Timeout) else None
            return f"{cause} within {seconds:g} seconds" if isinstance(seconds, int | float) else cause
    return "the Catalog API did not answer in time"


# The most of a reply that is not a JSON object that the error quotes back, in characters.
MAX_PREVIEW_CHARS = 80


def _not_an_object(app: AppContext, path: str, data: object) -> dict[str, Any]:
    """Map a JSON reply that is not an object to an error naming its type and a short preview.

    Every promoted route answers with an object, so a list, string, number or null means the
    producer or something in front of it is misbehaving. The preview is the reply itself,
    truncated, with the configured base URL masked in case the reply quotes it.
    """
    kind = "null" if data is None else type(data).__name__
    preview = _cap(_mask_base_url(json.dumps(data), app), MAX_PREVIEW_CHARS)
    logger.error("API reply was not a JSON object", route=path, reply_type=kind)
    return ToolFailure({"error": f"API returned a JSON {kind} where an object was expected: {preview}", "route": path})


async def _call(app: AppContext, method: str, path: str, **request: Any) -> dict[str, Any]:
    """Send one promoted Catalog API request; see `_send`. A reply that is not an object is an error."""
    return await _send(app, method, path, **request)


def _too_deep(path: str) -> ToolFailure:
    logger.error("API reply nested too deeply", route=path, limit=MAX_REPLY_DEPTH)
    return ToolFailure({"error": "API returned a reply nested too deeply to read", "route": path})


# The deepest nesting of objects and lists a reply may have. It is this server's own limit, so the same
# reply is sent or refused on every platform: how deep a JSON reader or serialiser can go otherwise
# depends on the stack of the machine it runs on. Real replies are a few levels deep.
MAX_REPLY_DEPTH = 500


def exceeds_depth(data: object, limit: int = MAX_REPLY_DEPTH) -> bool:
    """Whether `data` nests objects or lists more than `limit` levels deep, counted without recursion."""
    pending: list[tuple[object, int]] = [(data, 1)]
    while pending:
        node, depth = pending.pop()
        if isinstance(node, dict):
            children: Iterable[object] = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        if depth > limit:
            return True
        pending.extend((child, depth + 1) for child in children)
    return False


async def _send(app: AppContext, method: str, path: str, *, anonymous: bool = False, **request: Any) -> dict[str, Any]:
    """Send one promoted Catalog API request and map its reply or failure to a tool result.

    Each verb helper passes its own request keywords, and the per-route authorization
    decision is made in exactly one place. The reply is streamed and read only up to
    `MAX_RESPONSE_BYTES`; a longer one is abandoned with an error naming the limit, so an
    oversized reply is never held in memory or forwarded to the client.

    Every failure is a mapping whose `error` says what went wrong in words an agent can act
    on: the HTTP status with the producer's own reason for a 4xx, the stage that ran out of
    time for a timeout, the content type of a reply that is not JSON. It names the request
    by its `route` (the path, without the configured base URL, which may carry credentials),
    and the MCP registration marks it as an error result.
    """
    url = f"{app.base_url}{path}"
    try:
        async with app.client.stream(method, url, **request, **_auth(app, path, anonymous=anonymous)) as response:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError:
                return await _status_error(app, response, path)
            body = await _read_bounded(response, MAX_RESPONSE_BYTES)
            content_type = response.headers.get("content-type", "")
        try:
            data = json.loads(body)
        except ValueError:
            media_type = _cap(content_type.split(";", 1)[0].strip(), 100) or "no content type"
            logger.error("API reply was not JSON", route=path, content_type=media_type)
            return ToolFailure({"error": f"API returned a reply that is not JSON ({media_type})", "route": path})
        if exceeds_depth(data):
            return _too_deep(path)
        if not isinstance(data, dict):
            return _not_an_object(app, path, data)
        return data
    except ResponseTooLargeError as exc:
        logger.error("API response too large", route=path, limit_bytes=exc.limit)
        return ToolFailure(
            {
                "error": f"API response exceeded the {exc.limit:,}-byte limit",
                "detail": (
                    f"The Catalog API reply was larger than the {exc.limit:,} bytes this server reads from one request, "
                    "so it was abandoned and nothing from it was returned. Narrow the request if the tool allows it."
                ),
                "route": path,
            }
        )
    except RecursionError:
        return _too_deep(path)
    except httpx.TimeoutException as exc:
        logger.error("API request timed out", route=path, error=_mask_base_url(repr(exc), app))
        return ToolFailure({"error": f"API request timed out: {_timeout_cause(app, exc)}", "route": path})
    except Exception as exc:
        # An exception's text is not ours to vouch for, so the configured base URL, which may
        # carry credentials, is masked in what is logged and returned in case a client library
        # quotes the request URL back.
        logger.error("API request failed", route=path, error=_mask_base_url(repr(exc), app))
        message = _mask_base_url(str(exc).strip(), app) or type(exc).__name__
        return ToolFailure({"error": f"API request failed: {message}", "route": path})


# The route the startup probe asks for.
PROBE_ROUTE = "/api/graph/stats"

# How long the startup probe waits for the Catalog API before it reports that nothing answered.
PROBE_TIMEOUT_SECONDS = 5.0

# Marks the startup probe, so a Catalog API's access log (or a test's request log) can tell it from a tool call.
PROBE_HEADER = "X-GrooveMap-Startup-Probe"


async def probe_catalog_api(app: AppContext) -> bool:
    """Ask the Catalog API for its graph statistics and log whether it answered.

    This is the same request `get_graph_stats` makes, so a pass means the first tool call will
    work too. It never raises and never stops the server: a Catalog API that is still starting
    can come up later, and the tools report each failure when called. What it adds is the
    warning an operator needs, at startup, when `API_BASE_URL` points at nothing, or at a server
    that answers 404 because the path in it is wrong.
    """
    reply = await _call(app, "GET", PROBE_ROUTE, timeout=PROBE_TIMEOUT_SECONDS, headers={PROBE_HEADER: "1"})
    error = reply.get("error") if isinstance(reply, ToolFailure) else None
    if error is None:
        logger.info("✅ Catalog API answered", api_base_url=redact_url(app.base_url))
        return True
    if reply.get("status") == 404:
        logger.warning(
            "⚠️ A server answered 404 at the Catalog API address; check the path in API_BASE_URL, which must end where /api begins",
            api_base_url=redact_url(app.base_url),
            route=PROBE_ROUTE,
        )
        return False
    logger.warning(
        "⚠️ Catalog API did not answer; tools will fail until it does. Set API_BASE_URL to a running Catalog API",
        api_base_url=redact_url(app.base_url),
        reason=error,
    )
    return False


async def api_get(app: AppContext, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a promoted Catalog API GET route and preserve its JSON/error mapping."""
    return await _call(app, "GET", path, params=params)


async def api_post(app: AppContext, path: str, json_data: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a promoted Catalog API POST route and preserve its JSON/error mapping."""
    reply = await _call(app, "POST", path, json=json_data)
    if path == _NLQ_ROUTE and app.app_token and reply.get("status") == 401:
        # Catalog API refuses a presented token it does not accept (revoked, or without
        # `nlq:query`) before it reads the public cache. Ask once more without it, so a cached
        # answer is still returned. Only a 401 is retried, and only this once.
        reply = await _call(app, "POST", path, json=json_data, anonymous=True)
    return reply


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

    result = await agent_tools.find_path(
        driver=None,
        resolve_name=resolve_name,
        find_shortest_path_fn=find_shortest_path_fn,
        **kwargs,
    )
    if not isinstance(result, ToolFailure) and result.get("found") is False:
        # Two entities that exist and are not connected: an answer to the question, not a failure.
        return {**result, "reason": NO_PATH_REASON}
    return result
