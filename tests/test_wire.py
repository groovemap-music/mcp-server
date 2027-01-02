"""The real server, spoken to in MCP, against a real HTTP Catalog API with the producer's route shapes.

Every other module calls the tool handlers directly with a mocked context and a mocked HTTP
client, so none of them sees what a client sees: the JSON-RPC result with its `isError` flag,
the arguments after the SDK has validated them, and the request as it arrives at a server
that routes it the way the producer does. Each problem the 2026-12-14 review found in that gap
(a false "not found" for a name with `/`, failures sent as successes, unbounded arguments and
replies, `..` climbing out of a route) passed the whole suite before it was fixed.

Here the adapter runs as a separate process, launched the way a client launches it: over stdio,
and as the Streamable HTTP listener behind the bearer token. It talks to a Catalog API stand-in
served by uvicorn on loopback. The stand-in's routes are read from the promoted contract
(`contracts/catalog-api/mcp-server/v1/routes.json`), so a segment parameter matches exactly one
segment, as it does at the producer, and its handlers take the producer's query names, apply its
validation, and give its replies (as of the promoted producer commit). Every assertion is on the
wire: the `CallToolResult` the client receives, and the requests the stand-in recorded.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest
import uvicorn
from common.events import consent_purposes
from mcp import Client, StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, ElicitResult, TextContent
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response
from starlette.routing import Route


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator

    from starlette.requests import Request


pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = json.loads((ROOT / "contracts/catalog-api/mcp-server/v1/routes.json").read_text(encoding="utf-8"))
# Fresh per run, so no credential-shaped literal sits in the repository.
BEARER_TOKEN = secrets.token_urlsafe(24)  # the listener's MCP_HTTP_TOKEN in this test
APP_TOKEN = secrets.token_urlsafe(24)  # the delegated Catalog API app token in this test
MAX_RESPONSE_BYTES = 1_048_576
TRANSPORTS = ("stdio", "streamable-http")

# Identifiers the stand-in answers specially, the way the producer answers a miss or a huge row.
MISSING_ID = "404404"
HUGE_ID = "2097152"
# Replies that are small as compact JSON but were big once pretty-printed, and one too big to send.
FITS_ID = "200000"  # about 200,000 bytes compact: under the send limit, over it when indented
TOO_BIG_TO_SEND_ID = "400000"  # about 400,000 bytes compact: under the read limit, over the send limit
SHALLOW_NEST_ID = "400"  # nested 400 deep
DEEP_NEST_ID = "100000"  # nested too deep for the JSON reader
MAX_SEND_BYTES = 262_144
SURROGATE_ID = "55296"  # a reply holding the lone surrogate \ud800


# ---------------------------------------------------------------------------
# The Catalog API stand-in
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """One request as the stand-in received it, after the server decoded its path."""

    method: str
    path: str
    query: dict[str, list[str]]
    authorization: str | None
    body: Any
    probe: bool = False
    raw_path: str = ""  # the path as it arrived on the wire, before decoding


@dataclass
class Catalog:
    """The stand-in's address and every request it has received since the last `clear`."""

    base_url: str
    seen: list[Seen] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def clear(self) -> None:
        with self.lock:
            self.seen.clear()

    def requests(self) -> list[Seen]:
        """The tool requests received, leaving out the adapter's own startup probe."""
        with self.lock:
            return [seen for seen in self.seen if not seen.probe]

    def probes(self) -> list[Seen]:
        with self.lock:
            return [seen for seen in self.seen if seen.probe]


def _invalid(location: str, name: str, message: str, kind: str) -> JSONResponse:
    """FastAPI's request-validation reply, which is what the producer sends for a bad query value."""
    return JSONResponse({"detail": [{"type": kind, "loc": [location, name], "msg": message, "input": None}]}, status_code=422)


def _required(request: Request, *names: str) -> JSONResponse | None:
    for name in names:
        if name not in request.query_params:
            return _invalid("query", name, "Field required", "missing")
    return None


def _bounded_int(request: Request, name: str, default: int, low: int, high: int) -> int | JSONResponse:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not raw.lstrip("-").isdigit():
        return _invalid("query", name, "Input should be a valid integer", "int_parsing")
    value = int(raw)
    if not low <= value <= high:
        return _invalid("query", name, f"Input should be between {low} and {high}", "range")
    return value


def _delegated(request: Request) -> JSONResponse | None:
    if request.headers.get("authorization") != f"Bearer {APP_TOKEN}":
        return JSONResponse({"detail": "Not authenticated"}, status_code=401)
    return None


async def _search(request: Request) -> Response:
    if refusal := _required(request, "q"):
        return refusal
    query = request.query_params["q"]
    if len(query) < 3:
        return _invalid("query", "q", "String should have at least 3 characters", "string_too_short")
    limit = _bounded_int(request, "limit", 20, 1, 100)
    if isinstance(limit, JSONResponse):
        return limit
    return JSONResponse(
        {
            "query": query,
            "types": request.query_params.get("types", "artist,label,master,release").split(","),
            "media": request.query_params.getlist("media"),
            "country": request.query_params.getlist("country"),
            "limit": limit,
            "results": [{"type": "artist", "id": "23755", "name": "Miles Davis"}],
            "total": 1,
        }
    )


async def _node(request: Request) -> Response:
    node_id = request.path_params["node_id"]
    entity_type = request.query_params.get("type", "artist")
    if node_id == MISSING_ID:
        return JSONResponse({"error": f"{entity_type.capitalize()} '{node_id}' not found"}, status_code=404)
    return JSONResponse({"id": node_id, "name": node_id, "type": entity_type})


async def _collaborators(request: Request) -> Response:
    limit = _bounded_int(request, "limit", 20, 1, 100)
    if isinstance(limit, JSONResponse):
        return limit
    artist_id = request.path_params["artist_id"]
    if artist_id in {FITS_ID, TOO_BIG_TO_SEND_ID}:
        rows = int(artist_id) // 50
        return JSONResponse({"artist_id": artist_id, "collaborators": [{"id": n, "n": "x" * 30} for n in range(rows)]})
    if artist_id == SURROGATE_ID:
        return Response('{"artist_id":"1","collaborators":["\\ud800"]}', media_type="application/json")
    if artist_id in {SHALLOW_NEST_ID, DEEP_NEST_ID}:
        depth = int(artist_id)
        return Response('{"a":' * depth + "1" + "}" * depth, media_type="application/json")
    if artist_id == HUGE_ID:
        # A reply past the adapter's 1 MiB limit, as a runaway result set would be.
        return JSONResponse({"artist_id": artist_id, "collaborators": ["x" * 1024] * 2048})
    return JSONResponse({"artist_id": artist_id, "collaborators": [], "total": 0, "limit": limit})


async def _trends(request: Request) -> Response:
    if refusal := _required(request, "name"):
        return refusal
    return JSONResponse({"name": request.query_params["name"], "type": request.query_params.get("type", "artist"), "data": []})


async def _path(request: Request) -> Response:
    if refusal := _required(request, "from_name", "to_name"):
        return refusal
    depth = _bounded_int(request, "max_depth", 10, 1, 10)
    if isinstance(depth, JSONResponse):
        return depth
    params = request.query_params
    # The producer's answers: an unknown name is a 404, two entities with no path within max_depth are
    # `found: false` with an empty path, and two hubs are refused as too broad.
    for name, kind in (("from_name", "from_type"), ("to_name", "to_type")):
        if params[name] == "Unknown":
            return JSONResponse({"error": f"{params.get(kind, 'artist').capitalize()} 'Unknown' not found"}, status_code=404)
    if params["from_name"] == "Nobody":
        return JSONResponse({"found": False, "length": None, "path": []})
    if params["from_name"] == "Hub":
        return JSONResponse({"error": "path search too broad", "detail": "Both ends are very widely connected"}, status_code=422)
    return JSONResponse(
        {
            "found": True,
            "length": 1,
            "path": [
                {"id": params["from_name"], "name": params["from_name"], "type": params.get("from_type", "artist")},
                {"id": params["to_name"], "name": params["to_name"], "type": params.get("to_type", "artist")},
            ],
        }
    )


async def _lookup(request: Request) -> Response:
    return JSONResponse({"provider": request.path_params["provider"], "value": request.path_params["value"], "releases": []})


async def _nlq(request: Request) -> Response:
    body = await request.json()
    if body["query"] == "good reply with an error key":
        return JSONResponse({"answer": "Miles Davis recorded for Columbia.", "entities": [], "error": None})
    return JSONResponse({"answer": f"answered: {body['query']}", "entities": []})


async def _activity(request: Request) -> Response:
    if refusal := _delegated(request):
        return refusal
    return JSONResponse({"accepted": 1}, status_code=202)


async def _consent_get(request: Request) -> Response:
    if refusal := _delegated(request):
        return refusal
    return JSONResponse({"purposes": [{"purpose": purpose, "granted": False} for purpose in consent_purposes()]})


async def _consent_set(request: Request) -> Response:
    if refusal := _delegated(request):
        return refusal
    body = await request.json()
    return JSONResponse({"purpose": request.path_params["purpose"], "granted": body["granted"], "changed": True})


async def _static(request: Request) -> Response:
    return JSONResponse({"route": request.scope["path"]})


HANDLERS: dict[str, Callable[[Request], Awaitable[Response]]] = {
    "activity_events": _activity,
    "collaborators": _collaborators,
    "genre_tree": _static,
    "graph_stats": _static,
    "lookup": _lookup,
    "nlq_query": _nlq,
    "node": _node,
    "path": _path,
    "search": _search,
    "trends": _trends,
    "user_consent_get": _consent_get,
    "user_consent_set": _consent_set,
}


def _recorded(catalog: Catalog, handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        raw = await request.body()
        query: dict[str, list[str]] = {}
        for name, value in request.query_params.multi_items():
            query.setdefault(name, []).append(value)
        seen = Seen(
            request.method,
            request.scope["path"],
            query,
            request.headers.get("authorization"),
            json.loads(raw) if raw else None,
            "x-groovemap-startup-probe" in request.headers,
            request.scope["raw_path"].decode(),
        )
        with catalog.lock:
            catalog.seen.append(seen)
        return await handler(request)

    return endpoint


async def _not_found(request: Request, exc: Exception) -> Response:
    """FastAPI's reply for a path no route matches, which is what the producer sends."""
    status = exc.status_code if isinstance(exc, HTTPException) else 500
    return JSONResponse({"detail": "Not Found" if status == 404 else "Method Not Allowed"}, status_code=status)


def catalog_app(catalog: Catalog) -> Starlette:
    """Serve every operation the MCP adapter uses at the path and method the contract promotes."""
    routes = [
        Route(operation["path"], _recorded(catalog, HANDLERS[name]), methods=[operation["method"]])
        for name, operation in CONTRACT["operations"].items()
        if name in HANDLERS
    ]
    return Starlette(routes=routes, exception_handlers={404: _not_found, 405: _not_found})


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_for(url: str, *, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            httpx.get(url, timeout=1.0)
        except httpx.TransportError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
        else:
            return


@pytest.fixture(scope="module")
def catalog_server() -> Iterator[Catalog]:
    port = _free_port()
    catalog = Catalog(base_url=f"http://127.0.0.1:{port}")
    server = uvicorn.Server(uvicorn.Config(catalog_app(catalog), host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, name="catalog-api-stand-in", daemon=True)
    thread.start()
    try:
        _wait_for(f"{catalog.base_url}/api/graph/stats")
        yield catalog
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def catalog(catalog_server: Catalog) -> Catalog:
    catalog_server.clear()
    return catalog_server


# ---------------------------------------------------------------------------
# The adapter, as a client launches it
# ---------------------------------------------------------------------------

ENABLE_DELEGATED = "GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS"
SERVER_CODE = "from mcp_server.server import main; main()"


def _server_environment(catalog: Catalog, **extra: str) -> dict[str, str]:
    return {"API_BASE_URL": catalog.base_url, "GROOVEMAP_CATALOG_APP_TOKEN": APP_TOKEN, ENABLE_DELEGATED: "on", "OTEL_SDK_DISABLED": "true", **extra}


@contextlib.contextmanager
def _listener(catalog_server: Catalog, log_dir: Path, **extra: str) -> Iterator[str]:
    """Run `groovemap-mcp --transport streamable-http` on loopback, behind the bearer token."""
    port = _free_port()
    inherited = {name: value for name, value in os.environ.items() if not name.startswith(("OTEL_", "MCP_", "GROOVEMAP_", "API_"))}
    environment = {
        **inherited,
        **_server_environment(catalog_server, MCP_HOST="127.0.0.1", MCP_PORT=str(port), MCP_HTTP_TOKEN=BEARER_TOKEN, **extra),
    }
    log = (log_dir / "server.log").open("w", encoding="utf-8")
    out = (log_dir / "stdout.log").open("w", encoding="utf-8")
    process = subprocess.Popen(  # noqa: S603 -- this interpreter, fixed arguments
        [sys.executable, "-c", SERVER_CODE, "--transport", "streamable-http"], cwd=ROOT, env=environment, stdout=out, stderr=log
    )
    try:
        _wait_for(f"http://127.0.0.1:{port}/health")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        log.close()
        out.close()


@pytest.fixture(scope="module")
def http_listener(catalog_server: Catalog, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    with _listener(catalog_server, tmp_path_factory.mktemp("http-listener")) as url:
        yield url


@dataclass
class Wire:
    """Open MCP sessions to the adapter over one transport."""

    transport: str
    catalog: Catalog
    http_url: str | None
    errlog: Path
    extra: dict[str, str] = field(default_factory=dict)

    @contextlib.asynccontextmanager
    async def connect(self, *, elicit: bool | None = None, mode: str = "auto", answer: dict[str, Any] | None = None) -> AsyncIterator[Client]:
        """Connect as a client. `elicit` declares form elicitation and answers grant or decline.

        `answer`, when given, is what an accepting collector sends back instead of `{"grant": true}`.
        """
        callback = None
        if elicit is not None:

            async def callback(_context: Any, _params: Any) -> ElicitResult:
                if elicit:
                    return ElicitResult(action="accept", content={"grant": True} if answer is None else answer)
                return ElicitResult(action="decline")

        if self.transport == "stdio":
            parameters = StdioServerParameters(
                command=sys.executable, args=["-c", SERVER_CODE], env=_server_environment(self.catalog, **self.extra), cwd=str(ROOT)
            )
            with self.errlog.open("a", encoding="utf-8") as errlog:
                async with Client(stdio_client(parameters, errlog=errlog), elicitation_callback=callback, mode=mode) as client:
                    yield client
        else:
            assert self.http_url is not None
            async with (
                httpx2.AsyncClient(headers={"Authorization": f"Bearer {BEARER_TOKEN}"}, timeout=httpx2.Timeout(30.0, read=60.0)) as http,
                Client(streamable_http_client(self.http_url, http_client=http), elicitation_callback=callback, mode=mode) as client,
            ):
                yield client


@pytest.fixture(params=TRANSPORTS)
def wire(request: pytest.FixtureRequest, catalog: Catalog, tmp_path: Path) -> Wire:
    http_url = request.getfixturevalue("http_listener") if request.param == "streamable-http" else None
    return Wire(transport=request.param, catalog=catalog, http_url=http_url, errlog=tmp_path / "stdio-server.log")


def payload(result: CallToolResult) -> dict[str, Any]:
    """The tool's JSON, read from the one text block the adapter sends it in."""
    assert len(result.content) == 1
    block = result.content[0]
    assert isinstance(block, TextContent)
    data = json.loads(block.text)
    assert isinstance(data, dict)
    return data


def no_request_sent(catalog: Catalog) -> None:
    assert catalog.requests() == [], "the adapter sent a request it should have refused"


# ---------------------------------------------------------------------------
# What a client sees
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tools_are_listed_with_their_read_and_write_hints(wire: Wire) -> None:
    async with wire.connect() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert len(tools) == 16
    assert tools["search"].annotations is not None
    assert tools["search"].annotations.read_only_hint is True
    assert tools["set_consent"].annotations is not None
    assert tools["set_consent"].annotations.read_only_hint is False
    assert tools["set_consent"].annotations.destructive_hint is True
    assert tools["record_recommendation_outcome"].annotations is not None
    assert tools["record_recommendation_outcome"].annotations.read_only_hint is False


@pytest.mark.asyncio
async def test_nlq_query_is_not_marked_read_only_because_a_new_question_spends_an_allowance(wire: Wire) -> None:
    async with wire.connect() as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    annotations = tools["nlq_query"].annotations
    assert annotations is not None
    assert annotations.read_only_hint is False
    assert annotations.destructive_hint is False
    assert annotations.idempotent_hint is False
    assert annotations.open_world_hint is False


CATALOG_NAMES = 13
DELEGATED_NAMES = {"get_consent", "set_consent", "record_recommendation_outcome"}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize(
    ("token", "setting", "offered"),
    [
        (True, None, False),
        (True, "off", False),
        (True, "on", True),
        (False, None, False),
        (False, "off", False),
    ],
)
async def test_the_token_signs_nlq_and_the_delegated_tools_need_their_own_choice(
    catalog: Catalog, tmp_path: Path, transport: str, token: bool, setting: str | None, offered: bool
) -> None:
    """Token alone: NLQ is signed and the consent and outcome tools are neither listed nor callable. `on` adds them."""
    extra = {"GROOVEMAP_CATALOG_APP_TOKEN": APP_TOKEN if token else "", ENABLE_DELEGATED: setting or ""}
    with contextlib.ExitStack() as stack:
        http_url = stack.enter_context(_listener(catalog, tmp_path, **extra)) if transport == "streamable-http" else None
        wire = Wire(transport=transport, catalog=catalog, http_url=http_url, errlog=tmp_path / "stdio.log", extra=extra)
        async with wire.connect() as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            answer = await client.call_tool("nlq_query", {"query": "Who played with Coltrane?"})
            consent = await client.call_tool("get_consent", {})
            grant = await client.call_tool("set_consent", {"purpose": "model_training", "granted": False})

    assert len(names) == CATALOG_NAMES + (3 if offered else 0)
    assert names >= DELEGATED_NAMES if offered else names.isdisjoint(DELEGATED_NAMES)
    assert answer.is_error is False
    (nlq,) = [seen for seen in catalog.requests() if seen.path == "/api/nlq/query"]
    assert nlq.authorization == (f"Bearer {APP_TOKEN}" if token else None)
    consent_requests = [seen for seen in catalog.requests() if "consent" in seen.path]
    if offered:
        assert consent.is_error is False
        assert grant.is_error is False
        assert len(consent_requests) == 2
    else:
        assert consent.is_error is True
        assert grant.is_error is True
        assert consent_requests == []


def test_delegated_tools_on_without_a_token_stops_the_server_at_startup(catalog: Catalog) -> None:
    done = _start_and_wait(catalog, GROOVEMAP_CATALOG_APP_TOKEN="", **{ENABLE_DELEGATED: "on"})

    assert done.returncode != 0
    assert ENABLE_DELEGATED in done.stderr
    assert catalog.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["off", "OFF", "false", "0"])
async def test_an_explicit_off_is_a_choice_and_logs_no_warning(catalog: Catalog, tmp_path: Path, setting: str) -> None:
    errlog = tmp_path / "stderr.log"

    await _run_stdio(catalog, errlog, **{ENABLE_DELEGATED: setting})

    assert not any("Withheld" in line for line in errlog.read_text(encoding="utf-8").splitlines())


@pytest.mark.asyncio
async def test_a_token_without_the_choice_logs_one_line_naming_the_withheld_tools_and_the_setting(catalog: Catalog, tmp_path: Path) -> None:
    errlog = tmp_path / "stderr.log"

    await _run_stdio(catalog, errlog, **{ENABLE_DELEGATED: ""})

    lines = [line for line in errlog.read_text(encoding="utf-8").splitlines() if "Withheld" in line]
    assert len(lines) == 1
    assert all(name in lines[0] for name in DELEGATED_NAMES)
    assert f"{ENABLE_DELEGATED}=on" in lines[0]
    assert APP_TOKEN not in lines[0]


def test_an_unrecognised_delegated_tools_setting_stops_the_server_at_startup(catalog: Catalog) -> None:
    done = _start_and_wait(catalog, **{ENABLE_DELEGATED: "maybe"})

    assert done.returncode != 0
    assert ENABLE_DELEGATED in done.stderr
    assert catalog.seen == []


@pytest.mark.asyncio
async def test_a_search_reaches_the_producer_route_with_its_query_names(wire: Wire) -> None:
    """A renamed query parameter (`q`, `types`, `media`, `country`, `limit`) fails here: the route 422s or echoes it wrong."""
    async with wire.connect() as client:
        result = await client.call_tool(
            "search", {"query": "Miles Davis", "types": "Artist, release", "media": ["vinyl"], "country": ["Japan", " "], "limit": 100}
        )

    assert result.is_error is False
    data = payload(result)
    assert data["results"] == [{"type": "artist", "id": "23755", "name": "Miles Davis"}]
    assert (data["query"], data["types"], data["media"], data["country"], data["limit"]) == (
        "Miles Davis",
        ["artist", "release"],
        ["vinyl"],
        ["Japan"],
        100,
    )
    (seen,) = wire.catalog.requests()
    assert (seen.method, seen.path) == ("GET", "/api/search")
    assert seen.authorization is None  # a public route never carries the delegated token


@pytest.mark.asyncio
async def test_every_query_route_answers_on_the_wire(wire: Wire) -> None:
    async with wire.connect() as client:
        release = await client.call_tool("get_release_details", {"release_id": "249504"})
        trends = await client.call_tool("get_trends", {"name": "Funk / Soul", "entity_type": "Genre"})
        path = await client.call_tool("find_path", {"from_name": "Miles Davis", "from_type": "artist", "to_name": "Jazz", "to_type": "genre"})
        collaborators = await client.call_tool("get_collaborators", {"artist_id": 23755, "limit": 1})
        nlq = await client.call_tool("nlq_query", {"query": "Who played with Coltrane?"})

    assert [result.is_error for result in (release, trends, path, collaborators, nlq)] == [False] * 5
    assert payload(release) == {"id": "249504", "name": "249504", "type": "release"}
    # A query parameter carries a slash fine, which is why these tools accept one.
    assert payload(trends) == {"name": "Funk / Soul", "type": "genre", "data": []}
    assert [step["name"] for step in payload(path)["path"]] == ["Miles Davis", "Jazz"]
    assert payload(collaborators)["limit"] == 1
    assert payload(nlq)["answer"] == "answered: Who played with Coltrane?"
    assert [(seen.method, seen.path) for seen in wire.catalog.requests()] == [
        ("GET", "/api/node/249504"),
        ("GET", "/api/trends"),
        ("GET", "/api/path"),
        ("GET", "/api/collaborators/23755"),
        ("POST", "/api/nlq/query"),
    ]


# --- isError: a failure arrives as a failure, with the producer's reason (F3) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_producer_failure_arrives_flagged_as_an_error_with_its_reason(wire: Wire, mode: str) -> None:
    async with wire.connect(mode=mode) as client:
        missing = await client.call_tool("get_artist_details", {"artist_id": MISSING_ID})
        too_short = await client.call_tool("search", {"query": "ab"})

    assert missing.is_error is True
    assert payload(missing) == {"error": f"API returned HTTP 404: Artist '{MISSING_ID}' not found", "status": 404, "route": f"/api/node/{MISSING_ID}"}
    assert too_short.is_error is True
    assert payload(too_short)["error"] == "API returned HTTP 422: q: String should have at least 3 characters"


@pytest.mark.asyncio
async def test_a_refused_argument_arrives_flagged_as_an_error(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("search", {"query": "Miles Davis", "types": "artist,podcast"})

    assert result.is_error is True
    assert payload(result)["error"].startswith("Invalid types: has unknown type(s) podcast;")
    no_request_sent(wire.catalog)


# --- sizes: each argument and each reply is bounded (F2) ---


@pytest.mark.asyncio
async def test_an_oversized_argument_is_refused_before_any_request(wire: Wire) -> None:
    async with wire.connect() as client:
        query = await client.call_tool("search", {"query": "q" * 501})
        countries = await client.call_tool("search", {"query": "Miles Davis", "country": ["Japan"] * 65})
        genre = await client.call_tool("get_genre_details", {"genre_name": "g" * 501})

    assert [result.is_error for result in (query, countries, genre)] == [True, True, True]
    assert payload(query)["error"] == "query is too long: 501 characters; search accepts at most 500"
    assert payload(countries)["error"] == "country has too many entries: 65; search accepts at most 64"
    assert payload(genre)["error"] == "genre_name is too long: 501 characters; get_genre_details accepts at most 500"
    no_request_sent(wire.catalog)


@pytest.mark.asyncio
async def test_an_oversized_reply_is_abandoned_not_forwarded(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("get_collaborators", {"artist_id": HUGE_ID})

    assert result.is_error is True
    data = payload(result)
    assert data["error"] == f"API response exceeded the {MAX_RESPONSE_BYTES:,}-byte limit"
    assert data["route"] == f"/api/collaborators/{HUGE_ID}"
    assert sum(len(block.text) for block in result.content if isinstance(block, TextContent)) < 2_000
    assert [seen.path for seen in wire.catalog.requests()] == [f"/api/collaborators/{HUGE_ID}"]


# --- what is sent is what is counted, and only the adapter's own failures are failures (F3, F7, F13, F15) ---


@pytest.mark.asyncio
async def test_a_result_is_sent_as_compact_json_and_counted_on_what_is_sent(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("get_collaborators", {"artist_id": FITS_ID})

    assert result.is_error is False
    (block,) = result.content
    assert isinstance(block, TextContent)
    assert "\n" not in block.text
    assert ": " not in block.text[:40]
    assert len(block.text.encode()) <= MAX_SEND_BYTES
    assert len(json.dumps(json.loads(block.text), indent=2).encode()) > MAX_SEND_BYTES  # the old text would have been over the limit


@pytest.mark.asyncio
async def test_a_result_over_the_send_limit_is_refused_not_sent(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("get_collaborators", {"artist_id": TOO_BIG_TO_SEND_ID})

    assert result.is_error is True
    data = payload(result)
    assert data["error"].startswith("Result too large: ")
    assert f"over the {MAX_SEND_BYTES:,}-byte limit" in data["error"]
    assert "GROOVEMAP_MCP_MAX_RESULT_BYTES" in data["detail"]
    assert "Narrow the request with limit." in data["detail"]
    assert sum(len(block.text) for block in result.content if isinstance(block, TextContent)) < 2_000


@pytest.mark.asyncio
async def test_a_reply_nested_400_deep_is_sent_and_one_too_deep_to_read_is_the_tools_own_error(wire: Wire) -> None:
    async with wire.connect() as client:
        shallow = await client.call_tool("get_collaborators", {"artist_id": SHALLOW_NEST_ID})
        deep = await client.call_tool("get_collaborators", {"artist_id": DEEP_NEST_ID})

    assert shallow.is_error is False
    assert deep.is_error is True
    assert payload(deep) == {"error": "API returned a reply nested too deeply to read", "route": f"/api/collaborators/{DEEP_NEST_ID}"}


@pytest.mark.asyncio
async def test_a_good_reply_with_an_error_key_is_a_success(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("nlq_query", {"query": "good reply with an error key"})

    assert result.is_error is False
    assert payload(result) == {"answer": "Miles Davis recorded for Columbia.", "entities": [], "error": None}


@pytest.mark.asyncio
async def test_no_path_is_an_answer_an_unknown_name_and_two_hubs_are_failures(wire: Wire) -> None:
    arguments = {"from_type": "artist", "to_name": "Miles Davis", "to_type": "artist"}
    async with wire.connect() as client:
        none = await client.call_tool("find_path", {"from_name": "Nobody", **arguments})
        unknown = await client.call_tool("find_path", {"from_name": "Unknown", **arguments})
        hubs = await client.call_tool("find_path", {"from_name": "Hub", **arguments})

    assert none.is_error is False
    data = payload(none)
    assert (data["found"], data["path"], data["length"]) == (False, [], None)
    assert "not connected within max_depth" in data["reason"]
    assert "larger max_depth" in data["reason"]
    assert unknown.is_error is True
    assert payload(unknown)["error"] == "API returned HTTP 404: Artist 'Unknown' not found"
    assert hubs.is_error is True
    assert "path search too broad" in payload(hubs)["error"]


@pytest.mark.asyncio
async def test_a_reply_holding_a_lone_surrogate_still_arrives_escaped(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("get_collaborators", {"artist_id": SURROGATE_ID})

    assert result.is_error is False
    (block,) = result.content
    assert isinstance(block, TextContent)
    assert "\\ud800" in block.text
    assert json.loads(block.text)["collaborators"] == ["\ud800"]


@pytest.mark.asyncio
async def test_an_accepted_elicitation_with_the_wrong_content_grants_nothing_and_says_so_in_the_tools_shape(wire: Wire) -> None:
    async with wire.connect(elicit=True, answer={}) as client:
        result = await client.call_tool("set_consent", {"purpose": consent_purposes()[0], "granted": True})

    assert result.is_error is True
    data = payload(result)
    assert data["error"] == "consent not granted: the collector's answer could not be read"
    assert "Error executing tool" not in data["error"]
    assert "unchanged" in data["detail"].lower()
    no_request_sent(wire.catalog)


# --- slash: a value with "/" reaches the route whole, encoded; dot segments stay refused ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments", "value", "path"),
    [
        ("get_genre_details", {"genre_name": "Funk / Soul"}, "Funk / Soul", "/api/node/Funk%20%2F%20Soul"),
        ("get_style_details", {"style_name": "AC/DC"}, "AC/DC", "/api/node/AC%2FDC"),
        (
            "lookup_release",
            {"provider": "catalog_number", "value": "ABC 123/45"},
            "ABC 123/45",
            "/api/lookup/catalog_number/ABC%20123%2F45",
        ),
    ],
)
async def test_a_value_with_a_slash_arrives_whole_and_encoded(wire: Wire, tool: str, arguments: dict[str, str], value: str, path: str) -> None:
    async with wire.connect() as client:
        result = await client.call_tool(tool, arguments)

    assert result.is_error is False
    assert value in json.dumps(payload(result))
    (seen,) = wire.catalog.requests()
    assert seen.raw_path.split("?")[0] == path


@pytest.mark.asyncio
async def test_the_published_tool_list_says_a_slash_is_accepted_and_never_that_it_is_refused(wire: Wire) -> None:
    async with wire.connect() as client:
        tools = (await client.list_tools()).tools

    published = {tool.name: json.dumps([tool.description, tool.input_schema]) for tool in tools}
    for name, text in published.items():
        assert "cannot be sent" not in text, name
        assert "cannot be looked up" not in text, name
    for name, example in {"get_genre_details": "Funk / Soul", "get_style_details": "slash included", "lookup_release": "ABC 123/45"}.items():
        assert "slash included" in published[name]
        assert example in published[name]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["..", "a/../b", "a/./b", "a\\..\\b"])
async def test_a_dot_segment_is_still_refused_and_nothing_is_sent(wire: Wire, value: str) -> None:
    async with wire.connect() as client:
        genre = await client.call_tool("get_genre_details", {"genre_name": value})
        lookup = await client.call_tool("lookup_release", {"provider": "catalog_number", "value": value})

    assert genre.is_error is True
    assert payload(genre)["error"].startswith("Invalid genre_name: ")
    assert lookup.is_error is True
    assert payload(lookup)["error"].startswith("Invalid value: ")
    no_request_sent(wire.catalog)


@pytest.mark.asyncio
async def test_other_reserved_characters_travel_inside_one_segment(wire: Wire) -> None:
    async with wire.connect() as client:
        style = await client.call_tool("get_style_details", {"style_name": "Rhythm & Blues? #1 100%"})
        lookup = await client.call_tool("lookup_release", {"provider": "matrix", "value": "A1 ? B2 #3"})

    assert payload(style) == {"id": "Rhythm & Blues? #1 100%", "name": "Rhythm & Blues? #1 100%", "type": "style"}
    assert payload(lookup) == {"provider": "matrix", "value": "A1 ? B2 #3", "releases": []}
    assert [seen.path for seen in wire.catalog.requests()] == ["/api/node/Rhythm & Blues? #1 100%", "/api/lookup/matrix/A1 ? B2 #3"]


# --- dots: ".", ".." and empty never climb or drop a route segment (F5) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["..", ".", "", "  ", " .. "])
async def test_a_dot_segment_or_empty_value_is_refused_before_any_request(wire: Wire, value: str) -> None:
    async with wire.connect() as client:
        genre = await client.call_tool("get_genre_details", {"genre_name": value})
        lookup = await client.call_tool("lookup_release", {"provider": "barcode", "value": value})

    for result, name in ((genre, "genre_name"), (lookup, "value")):
        assert result.is_error is True
        assert payload(result)["error"].startswith(f"Invalid {name}: ")
    no_request_sent(wire.catalog)


BLANK_CALLS = [
    ("search", {"query": ""}, "query"),
    ("search", {"query": "   "}, "query"),
    ("get_trends", {"name": ""}, "name"),
    ("get_trends", {"name": " \t"}, "name"),
    ("find_path", {"from_name": "", "from_type": "artist", "to_name": "B", "to_type": "artist"}, "from_name"),
    ("find_path", {"from_name": "A", "from_type": "artist", "to_name": "  ", "to_type": "artist"}, "to_name"),
    ("nlq_query", {"query": ""}, "query"),
    ("nlq_query", {"query": "  "}, "query"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments", "name"), BLANK_CALLS)
async def test_a_blank_name_or_query_is_refused_before_any_request_like_the_path_tools(
    wire: Wire, tool: str, arguments: dict[str, str], name: str
) -> None:
    async with wire.connect() as client:
        result = await client.call_tool(tool, arguments)

    assert result.is_error is True
    body = payload(result)
    assert body["error"].startswith(f"Invalid {name}: must not be empty or blank (got ")
    assert body["detail"] == "No request was sent to the Catalog API."
    no_request_sent(wire.catalog)


@pytest.mark.asyncio
async def test_a_value_only_surrounded_by_spaces_is_still_sent_as_given(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("search", {"query": " Kraftwerk "})

    assert result.is_error is False
    (seen,) = wire.catalog.requests()
    assert seen.query["q"] == [" Kraftwerk "]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["Barcode", "BARCODE", "barcode"])
async def test_a_provider_in_any_case_reaches_the_producer_in_its_canonical_spelling(wire: Wire, provider: str) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("lookup_release", {"provider": provider, "value": "5012345678900"})

    assert result.is_error is False
    assert [seen.path for seen in wire.catalog.requests()] == ["/api/lookup/barcode/5012345678900"]


@pytest.mark.asyncio
async def test_a_name_made_of_dots_that_is_not_a_path_step_still_resolves(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("get_style_details", {"style_name": "..."})

    assert result.is_error is False
    assert payload(result) == {"id": "...", "name": "...", "type": "style"}
    assert [(seen.path, seen.query) for seen in wire.catalog.requests()] == [("/api/node/...", {"type": ["style"]})]


# --- delegated writes: the token goes to the delegated routes, and a grant asks the collector (F4) ---


@pytest.mark.asyncio
async def test_a_delegated_write_carries_the_app_token(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("record_recommendation_outcome", {"impression_id": "imp-1", "item_id": "item-1", "outcome": "Saved"})

    assert result.is_error is False
    assert payload(result) == {"accepted": 1}
    (seen,) = wire.catalog.requests()
    assert (seen.method, seen.path, seen.authorization) == ("POST", "/api/activity/events", f"Bearer {APP_TOKEN}")
    assert seen.body == {"event_type": "recommendation.saved", "impression_id": "imp-1", "item_id": "item-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_consent_grant_is_sent_only_when_the_collector_accepts(wire: Wire, mode: str) -> None:
    purpose = consent_purposes()[0]

    async with wire.connect(elicit=False, mode=mode) as client:
        declined = await client.call_tool("set_consent", {"purpose": purpose, "granted": True})
    assert declined.is_error is True
    assert payload(declined)["error"] == "consent not granted: the collector did not confirm it"
    no_request_sent(wire.catalog)

    async with wire.connect(elicit=True, mode=mode) as client:
        accepted = await client.call_tool("set_consent", {"purpose": purpose, "granted": True})
    assert accepted.is_error is False
    assert payload(accepted) == {"purpose": purpose, "granted": True, "changed": True}
    (seen,) = wire.catalog.requests()
    assert (seen.method, seen.path, seen.authorization, seen.body) == (
        "PUT",
        f"/api/user/consent/{purpose}",
        f"Bearer {APP_TOKEN}",
        {"granted": True},
    )


@pytest.mark.asyncio
async def test_a_client_that_cannot_ask_gets_no_grant(wire: Wire) -> None:
    async with wire.connect() as client:
        result = await client.call_tool("set_consent", {"purpose": consent_purposes()[0], "granted": True})

    assert result.is_error is True
    assert payload(result)["error"] == "consent not granted: this client cannot ask the collector to confirm it"
    no_request_sent(wire.catalog)


# ---------------------------------------------------------------------------
# API_BASE_URL: checked once at startup; credentials and search text stay out of the log
# ---------------------------------------------------------------------------

PASSWORD = "hunter2-" + secrets.token_hex(4)
SEARCH_TEXT = "zanzibar-secret-query"
LOG_LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[[a-z]+ *\] \S")


async def _run_stdio(catalog: Catalog, errlog: Path, *, calls: bool = True, **environment: str) -> list[CallToolResult]:
    """Start the server over stdio with the given environment, run a search and an unknown tool, return both results."""
    parameters = StdioServerParameters(
        command=sys.executable, args=["-c", SERVER_CODE], env={**_server_environment(catalog), **environment}, cwd=str(ROOT)
    )
    with errlog.open("a", encoding="utf-8") as sink:
        async with Client(stdio_client(parameters, errlog=sink)) as client:
            results = [await client.call_tool("search", {"query": SEARCH_TEXT})]
            with contextlib.suppress(Exception):
                results.append(await client.call_tool("nosuch", {}))
            return results


@pytest.mark.asyncio
async def test_userinfo_and_search_text_stay_out_of_the_log_and_every_line_has_one_format(catalog: Catalog, tmp_path: Path) -> None:
    host = catalog.base_url.removeprefix("http://")
    errlog = tmp_path / "stderr.log"

    (result, *_) = await _run_stdio(
        catalog, errlog, API_BASE_URL=f"http://svc:{PASSWORD}@{host}", GROOVEMAP_CATALOG_APP_TOKEN="", **{ENABLE_DELEGATED: ""}
    )

    assert result.is_error is False
    (seen,) = catalog.requests()
    assert seen.authorization is not None  # userinfo still reaches the producer
    lines = errlog.read_text(encoding="utf-8").splitlines()
    assert lines, "expected the server to log something"
    for secret in (PASSWORD, SEARCH_TEXT):
        assert not any(secret in line for line in lines)
    assert [line for line in lines if not LOG_LINE.match(line)] == []  # one record per line, one format
    assert any("Tool 'nosuch' failed" in line for line in lines)  # an SDK record, in the server's format
    assert not any("HTTP Request" in line or "httpx" in line for line in lines)


@pytest.mark.asyncio
async def test_over_http_uvicorns_records_use_the_servers_one_format_on_stderr(catalog: Catalog, tmp_path: Path) -> None:
    with _listener(catalog, tmp_path) as url:
        async with Wire("streamable-http", catalog, url, tmp_path / "unused.log").connect() as client:
            await client.call_tool("search", {"query": SEARCH_TEXT})
        httpx.get(url.removesuffix("/mcp") + "/health", timeout=10)
        httpx.get(url, timeout=10)  # refused without the token: still an access line

    lines = (tmp_path / "server.log").read_text(encoding="utf-8").splitlines()
    assert any("Started server process" in line for line in lines)
    assert any("GET /health" in line for line in lines)  # uvicorn's access line
    assert [line for line in lines if not LOG_LINE.match(line)] == []  # no `INFO:     ` lines
    assert not any(SEARCH_TEXT in line or BEARER_TOKEN in line for line in lines)
    assert (tmp_path / "stdout.log").read_text(encoding="utf-8") == ""  # stdout stays the protocol channel


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["/", "//"])
async def test_a_trailing_slash_in_the_base_url_still_reaches_the_route(catalog: Catalog, tmp_path: Path, suffix: str) -> None:
    (result, *_) = await _run_stdio(catalog, tmp_path / "stderr.log", API_BASE_URL=catalog.base_url + suffix)

    assert result.is_error is False
    (seen,) = catalog.requests()
    assert seen.path == "/api/search"


def _start_and_wait(catalog: Catalog, **environment: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **_server_environment(catalog), **environment}
    return subprocess.run(  # noqa: S603 -- this interpreter, fixed arguments
        [sys.executable, "-c", SERVER_CODE], cwd=ROOT, env=env, input="", capture_output=True, text=True, timeout=60, check=False
    )


@pytest.mark.parametrize(
    "value",
    ["127.0.0.1:8004", "ftp://host", "http://", "http://host/#frag", "http://host:notaport", "http://host/?api_key=QUERYSECRET", "http://h/p?x=1"],
)
def test_an_unusable_base_url_stops_the_server_at_startup_without_printing_it(catalog: Catalog, value: str) -> None:
    done = _start_and_wait(catalog, API_BASE_URL=value)

    assert done.returncode != 0
    assert "API_BASE_URL" in done.stderr
    assert "QUERYSECRET" not in done.stderr + done.stdout
    assert "gateway" not in done.stderr  # there is no setting that adds a header
    assert catalog.seen == []


def test_userinfo_beside_an_app_token_stops_the_server_at_startup(catalog: Catalog) -> None:
    host = catalog.base_url.removeprefix("http://")

    done = _start_and_wait(catalog, API_BASE_URL=f"http://svc:{PASSWORD}@{host}")  # the environment helper sets the app token

    assert done.returncode != 0
    assert "GROOVEMAP_CATALOG_APP_TOKEN" in done.stderr
    assert PASSWORD not in done.stderr + done.stdout
    assert catalog.seen == []
