# MCP server configuration

The server has three application settings:

| Setting | Default | Purpose |
| --- | --- | --- |
| `API_BASE_URL` | `http://localhost:8004` | Base URL for the GrooveMap Catalog API. Checked once at startup: it must start with `http://` or `https://` and name a host, and the server exits with a message naming the problem (never the value) if it carries a `?query` or `#fragment`, or carries `user:password@` while `GROOVEMAP_CATALOG_APP_TOKEN` is set (the delegated tools need an address without userinfo). Trailing slashes are removed. A path is kept as a prefix in front of each route. |
| `GROOVEMAP_CATALOG_APP_TOKEN` | unset | Catalog API app token. Signs `nlq_query` (scope `nlq:query`) and the three delegated tools (scopes `activity:write`, `consent:read`, `consent:write`) |
| `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS` | `off` | `on` (or `true`, `1`, `yes`) offers `get_consent`, `set_consent` and `record_recommendation_outcome`; unset or `off` leaves the token signing `nlq_query` only. Any other value, or `on` without a token, stops startup. With a token and the setting unset, startup logs one line naming the withheld tools and this setting; an explicit `off` is a choice and logs nothing |
| `GROOVEMAP_MCP_MAX_RESULT_BYTES` | `262144` | The most one tool result may send to the client, counted on the compact JSON text that is sent. A larger result is refused with `Result too large`, not cut. A value that is not a whole number of at least 1,024 stops startup |

Streamable HTTP adds four listener settings, described under
[Streamable HTTP bind](#streamable-http-bind).

`app_lifespan` reads all three once at startup. The server reads no other credential variable,
and it adds an authorization header only to the delegated routes and to `/api/nlq/query` — every other catalog route is
still requested with no credential at all, so the server and its Catalog API connection
belong inside a trusted deployment boundary either way. With
`GROOVEMAP_CATALOG_APP_TOKEN` unset the server does not offer the delegated tools.
See [transports and security](security.md).

## Natural language questions

Catalog API answers a question from its public cache for anyone, but runs a new one only for a
caller whose app token has the `nlq:query` scope; each such question counts against the token
owner's daily allowance and a global daily budget. `nlq_query` sends `GROOVEMAP_CATALOG_APP_TOKEN`
on `/api/nlq/query`, so that token needs the `nlq:query` scope (in addition to the delegated
scopes, if the delegated tools are used). Without a token, only publicly cached questions are
answered. To allow new questions but offer no write tool, mint the token with `nlq:query` alone and
leave the delegated-tools setting unset. Catalog API refuses a token that is revoked or lacks
the scope with a 401 before it reads the cache, so on a 401 the server asks once more without the
token: a cached question is still answered. If that second request is also refused with 401, the
tool reports `sign-in required`, saying the configured token was refused (revoked or without the
scope), or that none is configured. No other status is retried. A daily allowance or budget
refusal (429) is reported as `daily question limit reached`, and the per-minute rate limit as
`too many questions in a short time, try again shortly`; both carry `retry_after_seconds` when
Catalog API gives one. Any other 429 is reported as a plain `API returned HTTP 429`.
Questions are limited to 500 characters.

## Delegated app token

The three delegated tools — `record_recommendation_outcome`, `get_consent`, and
`set_consent` — act for a collector, so they need a credential that says whose account they
are acting on. `GROOVEMAP_CATALOG_APP_TOKEN` is that credential and the only way to supply
one. `app_lifespan` reads it once at startup; no tool accepts it as an argument, no tool can
reach the environment, and it appears in no input schema.

Delegation is opt-in twice: the token, and `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on`. The token alone signs `nlq_query` only, so a
deployment can have natural-language questions without the writes. `get_consent` is behind the
same setting because it reads the token owner's private decisions. With either missing the server still starts, the thirteen catalog
tools behave exactly as they always have, and the three delegated tools are not offered:
`tools/list` returns the catalog tools only. Setting the token adds two writes to what an
assistant can do, recording recommendation outcomes and granting or revoking consent. A
consent grant still needs the collector's own confirmation through the MCP client (see the
[tool reference](tools.md#delegated-tools)).

### Minting the token

The token is a `catalog-api` app token minted by the collector whose account it acts for,
from their own session. `catalog-api` returns the plaintext exactly once at mint time and
can never recover it, so capture it then:

```bash
curl -X POST "$API_BASE_URL/api/user/app-tokens" \
  -H "Authorization: Bearer <the collector's session token>" \
  -H "Content-Type: application/json" \
  -d '{"name": "mcp-server delegation", "scopes": ["activity:write", "consent:read", "consent:write", "nlq:query"]}'
```

Three scopes, one per delegated tool, plus `nlq:query` for `nlq_query`:

| Scope | Grants | Used by |
| --- | --- | --- |
| `activity:write` | Recording an outcome against a recommendation | `record_recommendation_outcome` |
| `consent:read` | Reading the collector's consent decisions | `get_consent` |
| `consent:write` | Granting or revoking one consent purpose | `set_consent` |
| `nlq:query` | Running a new natural-language question (counts against the owner's daily allowance) | `nlq_query` |

Grant only the scopes the deployment actually uses. A server that never reports outcomes
does not need `activity:write`.

Supply the result to the server the way any other secret reaches it — not on a command line
and not in a committed client configuration:

```bash
API_BASE_URL=http://localhost:8004 GROOVEMAP_CATALOG_APP_TOKEN="$(cat ~/.config/groovemap/app-token)" uv run groovemap-mcp
```

Revoke the token in `catalog-api` if it is exposed; this repository holds no copy of it and
has no way to invalidate one.

### Producer requirement: catalog-api must accept these scopes

`catalog-api` `v0.2.0` and later include the three scopes in its app-token vocabulary and
accept a scoped app token on `POST /api/activity/events`, `GET /api/user/consent`, and
`PUT /api/user/consent/{purpose}`; the producer revision pinned by the promoted contract is
one of them. An older producer allows only `collection:read` and authenticates those routes
with a session alone. Against such a producer a configured token is accepted by this adapter
and rejected by the producer, which surfaces here as an `API returned HTTP 401` or `403`
error result carrying the producer's reason, rather than a delegation error.

### What delegation deliberately cannot do

Erasure and export are session-only rights. The promoted contract carries
`POST /api/user/erasure` and `GET /api/user/export`, and this server exposes neither as a
tool, so no app token configured here can destroy an account's data or drain a copy of it.
A collector exercises those rights themselves, in their own session. See
[ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)
in the `design` repository for the events, consent, and deletion model these routes
implement, and [transports and security](security.md) for the boundary this adapter keeps.

## Transport selection

| CLI form | Result |
| --- | --- |
| no transport flag | `stdio` |
| `--transport streamable-http`, `-t streamable-http`, or `--transport=streamable-http` | Streamable HTTP |
| `--help` / `--version` | Print usage (with the environment settings) or the version, then exit 0 without starting a server |
| an unknown option, or a transport value other than `stdio` or `streamable-http` | Usage on stderr, exit 2; nothing is started |

The flag is the only way to choose the transport: there is no environment variable for it. Everything
before the protocol starts, other than `--help` and `--version` output, stays off stdout, which is the stdio protocol channel.

Streamable HTTP keeps the SDK's path `/mcp`, stateful sessions, and streaming responses.

### Streamable HTTP bind

`main()` reads these settings only when Streamable HTTP is selected, and stops with an error
before serving anything if one cannot be used:

| Setting | Default | Image default | Purpose |
| --- | --- | --- | --- |
| `MCP_HOST` | `127.0.0.1` | `0.0.0.0` | Address the listener binds |
| `MCP_PORT` | `8000` | `8000` | TCP port, 1 to 65535; any other value stops startup with an error |
| `MCP_ALLOWED_HOSTS` | empty | empty | Comma-separated `Host` header values accepted on `/mcp` in addition to loopback |
| `MCP_ALLOWED_ORIGINS` | empty | empty | Comma-separated `Origin` header values accepted on `/mcp` in addition to loopback |
| `MCP_HTTP_TOKEN` | unset | unset | Bearer token every request except `GET /health` must present |
| `MCP_HTTP_TOKEN_FILE` | unset | unset | Path of a file holding the token; wins over `MCP_HTTP_TOKEN` |

#### Bearer token

With a token configured, every request except `GET /health` must carry
`Authorization: Bearer <token>`. Anything else, including a missing header, another scheme, or
a wrong token, gets `401` with `WWW-Authenticate: Bearer`, before the Host and Origin checks
and before any MCP handling. The comparison runs in constant time. The token is never logged:
the startup line records only `bearer_token_required`, and neither the settings' repr nor any
error message carries it.

`MCP_HTTP_TOKEN_FILE` follows the `_FILE` convention the other GrooveMap services use for
secrets (`common.config.get_secret`): when it is set, the file is read and stripped of
surrounding whitespace, and `MCP_HTTP_TOKEN` is ignored. A file that cannot be read or holds
only whitespace stops startup, naming the path but never the content, so a mounted but empty
secret cannot quietly turn authentication off. Prefer the file form, mounted as a Docker or
Kubernetes secret, over passing the value on a command line.

A bind other machines can reach must have a token. When `MCP_HOST` is not loopback
(`127.0.0.0/8`, `::1`, or `localhost`) and no token is configured, `groovemap-mcp` exits with
`MCP_HOST=... accepts connections from other machines, so MCP_HTTP_TOKEN or
MCP_HTTP_TOKEN_FILE must supply a bearer token; refusing to start without one`. The image binds
`0.0.0.0`, so it always needs one. A loopback bind without a token keeps serving with no
authentication, for local development; set a token there too and it is enforced the same way.

Generate a token with enough entropy to resist guessing, for example
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`, and configure the MCP client
to send it as a bearer token.

DNS rebinding protection is on for every bind address. `/mcp` always accepts the loopback
names `127.0.0.1:*`, `localhost:*`, and `[::1]:*` (so a client on the same host, or on the
host side of a published container port, works without configuration) plus each
`MCP_ALLOWED_HOSTS` entry. Any other `Host` gets `421`. An entry matches the header exactly;
end it in `:*` to accept any port, as in `mcp.example.com:*`. A reverse proxy that forwards its
own public name therefore needs that name listed. A request with no `Origin`, as from a
non-browser MCP client, is accepted; a browser `Origin` that is neither loopback nor listed
gets `403`.

`GET /health` answers `{"status": "healthy", "service": "mcp-server"}` with `200` whenever
the listener is serving. It sits outside the Host check so an orchestrator can probe the
container by its own address, and it does not call the Catalog API, so it reports the adapter
process, not the upstream. The image's `HEALTHCHECK` probes it on loopback at `MCP_PORT`, so
keep `MCP_HOST` at `0.0.0.0` in the image (or pass `--no-healthcheck` when running the image
with the `stdio` transport). The server exposes no other HTTP routes.

The Host and Origin headers are not access control: any client that reaches the port can
send an accepted `Host`. The bearer token is the access control. See
[transports and security](security.md).

## OpenTelemetry metrics and traces

`main()` calls `common.telemetry.setup_telemetry("mcp-server")` on startup and
`shutdown_telemetry()` before exiting, in both `stdio` and Streamable HTTP transport. One call
installs both a `MeterProvider` and a `TracerProvider`, and the matching shutdown force-flushes
and shuts down both, so a stdio session that ends the moment its client disconnects still
exports its last metrics and its last spans. That exit flush is bounded by
`GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` (see [the exit flush](#the-exit-flush)); every other
setting is a standard OpenTelemetry environment variable:

| Variable | Meaning | Default |
| --- | --- | --- |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Collector base URL, for example `http://otel-collector:4318` | unset, which disables export |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | Metrics-only endpoint override | falls back to `OTEL_EXPORTER_OTLP_ENDPOINT` |
| `OTEL_METRICS_EXPORTER` | `otlp` or `none` | `otlp` |
| `OTEL_METRIC_EXPORT_INTERVAL` | Push interval in milliseconds | SDK default |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` | Traces-only endpoint override | falls back to `OTEL_EXPORTER_OTLP_ENDPOINT` |
| `OTEL_TRACES_EXPORTER` | `otlp` or `none` | `otlp` |
| `OTEL_TRACES_SAMPLER` | Sampler name the SDK understands | `parentbased_traceidratio` |
| `OTEL_TRACES_SAMPLER_ARG` | Sampling ratio for the ratio samplers | `1.0` |
| `OTEL_PROPAGATORS` | Propagator selection | W3C TraceContext plus baggage |
| `OTEL_SDK_DISABLED` | Standard SDK kill switch | `false` |
| `OTEL_SERVICE_NAME` | `service.name`, overriding the `mcp-server` default | `mcp-server` |
| `OTEL_RESOURCE_ATTRIBUTES` | Extra resource attributes, for example `service.namespace=groovemap,deployment.environment.name=dev` | empty |
| `OTEL_SEMCONV_STABILITY_OPT_IN` | HTTP semantic-convention selection | `http` |
| `OTEL_EXPORTER_OTLP_TIMEOUT` | Seconds one export may take, retries included, over the whole run | `10` (SDK default) |
| `GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` | Seconds the exit path waits for the last spans and metrics; `0` drops them without waiting | `2` |

With `OTEL_EXPORTER_OTLP_ENDPOINT` unset (the default for local development), the server
installs no-op meter and tracer providers and starts and behaves exactly as it would without
the `otel` extra — telemetry never fails startup or blocks a tool call. The two signals are
independent: `OTEL_TRACES_EXPORTER=none` with an endpoint set keeps metrics flowing and creates
no spans at all.

Both signals are pushed over OTLP/HTTP-protobuf, never scraped: this server does not expose a
`/metrics` endpoint.

### The exit flush

The exit flush runs on its own thread, and `main()` waits for it at most
`GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` seconds (default `2`). The same value goes to
`shutdown_telemetry` as the providers' flush and shutdown timeout. A separate bound is needed
because that timeout does not cap the whole shutdown: the SDK's batch span processor ignores
its flush timeout, the tracer provider's shutdown takes none, and each OTLP export retries with
backoff for up to `OTEL_EXPORTER_OTLP_TIMEOUT`. With the collector down, a stdio session used to
take about 25 seconds to exit after its client closed stdin.

When the collector answers in time, nothing changes. When it does not, the unsent spans and
metrics are dropped and the process exits. The SDK's own interpreter-exit hooks are
unregistered first, because they would rerun the same retrying export. In both cases the SDK's
per-attempt warnings stay off stderr, and a failed flush is reported in one line:

```text
groovemap-mcp: telemetry could not be flushed within 2s, so unsent spans and metrics were dropped (...)
```

`OTEL_EXPORTER_OTLP_TIMEOUT` is left at the SDK default because it caps every export the
server makes while it runs, not only the last one. Raise
`GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` for a collector that is slow to answer; set it to `0`
to never wait at exit. A value that is not a non-negative number is reported once at startup,
and the default is used.

### Metrics

The lifespan-owned Catalog API client used by `catalog_api.api_get`/`api_post` is instrumented
via `instrument_httpx`, emitting `http.client.request.duration`. Every registered tool handler
additionally records `groovemap.mcp.tool.calls` (counter) and `groovemap.mcp.tool.duration`
(histogram, seconds). The counter has `tool` and `outcome` (`success` or `error`); the
histogram has only `tool`.

`setup_telemetry` also installs the process view — `process.cpu.time`,
`process.cpu.utilization`, `process.memory.usage`, `process.memory.virtual`,
`process.thread.count`, `process.open_file_descriptor.count`, `process.context_switches`, and
the CPython garbage-collection counter — with no code in this repository. Alongside it,
`app_lifespan` starts `start_event_loop_monitor()`, which samples
`groovemap.runtime.event_loop.lag` (histogram, seconds) once a second. The transport owns the
loop: `mcp.run()` creates it and the lifespan is the first code in this process to run inside
it, so that is where the sampler is started, in both `stdio` and Streamable HTTP transport.

### Spans

| Span | Kind | Attributes |
| --- | --- | --- |
| `tools/call {tool}` | `SERVER` | MCP SDK attributes, including the method, protocol version, and tool name |
| `mcp.tool {tool}` | `INTERNAL` | `tool`, `outcome` (`success` or `error`), plus `error.type` with status `ERROR` when the handler raises |
| the Catalog API request | `CLIENT` | from `instrument_httpx`. The span's name is route-templated, but its URL attributes carry the full request URL: search text, barcodes and questions. Userinfo is redacted by the instrumentation |

The MCP SDK's middleware extracts any trace context carried in MCP request metadata and opens
the server span. With no incoming context, as in an ordinary stdio session, that SDK span is
the trace root. `mcp.tool {tool}` stays current for the whole handler, which makes the Catalog
API request its child and puts `traceparent` on the outbound request. `{tool}` comes from the
closed set of registered tool names, never from an argument. A handled `{"error": ...}` result
sets `outcome=error` without failing the adapter span; a raised exception additionally sets
status `ERROR` and `error.type` without attaching its message or stack trace. Per-span call
counts and durations are derived by the collector's `spanmetrics` connector, never emitted
here.

See the
[runtime telemetry boundary](https://github.com/groovemap-music/python-libraries/blob/main/docs/runtime.md#telemetry-boundary)
for the full contract these calls rely on.

## Local examples

Use the default `stdio` transport:

```bash
API_BASE_URL=http://localhost:8004 uv run groovemap-mcp
```

Select the loopback-only Streamable HTTP listener for a local integration test:

```bash
API_BASE_URL=http://localhost:8004 uv run groovemap-mcp --transport streamable-http
```

Run the image behind a reverse proxy that forwards `Host: mcp.example.com`, with the port
published on loopback only and the token mounted as a secret file:

```bash
docker run --rm -p 127.0.0.1:8000:8000 \
  --mount type=bind,source="$HOME/.config/groovemap/mcp-http-token",target=/run/secrets/mcp_http_token,readonly \
  -e MCP_HTTP_TOKEN_FILE=/run/secrets/mcp_http_token \
  -e API_BASE_URL=http://catalog-api:8004 \
  -e MCP_ALLOWED_HOSTS=mcp.example.com \
  mcp-server:local
```

`scripts/probe-http-transport.py http://127.0.0.1:8000` checks `/health` and completes an MCP
`initialize` against a running listener. With `MCP_HTTP_TOKEN` in its environment it also
checks that a request without the token, or with a wrong one, gets `401`, and sends the token
on the rest; it never takes the token as an argument. `just image` runs it against the built
image through a published port, after checking that the image refuses to start without a
token. A hosted deployment still needs TLS and network controls in front of the listener.

The [`deployment` configuration guide](https://github.com/groovemap-music/deployment/blob/main/docs/configuration.md)
owns production values and secret injection. This repository owns only the setting consumed
by the MCP adapter.
