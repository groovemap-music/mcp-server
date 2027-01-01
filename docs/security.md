# Transports and security

The server supports the MCP SDK's `stdio` and `streamable-http` transports.

## `stdio`

`stdio` is the default. An MCP client launches `groovemap-mcp`, communicates over the
child process's standard streams, and controls who can invoke tools. This is the preferred
local-development and desktop-client boundary.

## Streamable HTTP

`groovemap-mcp --transport streamable-http` starts the pinned SDK's stateful Streamable HTTP
transport at `http://127.0.0.1:8000/mcp`, with `GET /health` beside it. `MCP_HOST` and
`MCP_PORT` move the bind, and `MCP_ALLOWED_HOSTS` and `MCP_ALLOWED_ORIGINS` widen the headers
`/mcp` accepts; see [configuration](configuration.md#streamable-http-bind). The image sets
`MCP_HOST=0.0.0.0` and selects this transport by default, so a published container port
reaches the listener.

### Bearer token

The listener authenticates callers with one shared bearer token, `MCP_HTTP_TOKEN` or the file
named by `MCP_HTTP_TOKEN_FILE` (see
[configuration](configuration.md#bearer-token)). With a token configured, every request except
`GET /health` needs `Authorization: Bearer <token>` and gets `401` otherwise; the comparison
is constant-time, and the token is never logged. A bind that other machines can reach
refuses to start without a token, so the image cannot serve the tools, including the
delegated write tools that act for the collector who minted `GROOVEMAP_CATALOG_APP_TOKEN`, to
an unauthenticated network caller. A loopback bind without a token stays unauthenticated for
local development; anything that can run code on that machine can reach it.

The token is a single shared secret, not per-user identity: every holder has every tool, and
rotating it means restarting the server with a new value and updating each client. It is sent
in clear text over plain HTTP, so anything beyond loopback or a private network needs TLS in
front of the listener.

### Host and Origin checks

DNS rebinding protection stays on for every bind address: `/mcp` refuses a `Host` other than
loopback or a listed name with `421`, and a browser `Origin` other than loopback or a listed
origin with `403`. That stops a web page from driving the listener through a rebound DNS name.
It is not authentication: any client that can open a connection to the port can send an
accepted `Host` header. The bearer token is the access control.

This repository does not configure TLS termination, ingress, or network policy. Publish the
port on loopback or a private network, and terminate TLS in front of it before it crosses an
untrusted network. That design is owned by the
[`deployment`](https://github.com/groovemap-music/deployment) repository.

## Catalog API authentication boundary

The catalog routes are public, no-token Catalog API routes, except that `nlq_query` and the
three delegated tools carry a scoped app token supplied by configuration; erasure and export are never exposed as tools. Unless `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on`, the token serves `nlq_query` only.
`API_BASE_URL` must therefore still identify a Catalog API endpoint reachable only within the
trusted local or deployment boundary, because the catalog half of the surface is protected by
that boundary and nothing else.

`API_BASE_URL` may carry `user:password@` userinfo, and nothing else: a `?query` or `#fragment` stops
startup, because a credential in a query would travel in clear in every request URL and every
trace. Userinfo is refused too when `GROOVEMAP_CATALOG_APP_TOKEN` is set, since the HTTP client would
send it as a Basic header in place of the token's Bearer header; use an address without userinfo
for the delegated tools. Userinfo stays out of logs and tool results. The startup log prints the
URL with each part masked as `***`, error logs and results replace the base URL with
`<API_BASE_URL>` wherever an exception quotes it, and a failed tool call names only the route
path. The HTTP client's own request log, which prints every request URL, is turned down to
warnings at startup, so neither the credentials nor search text, barcodes or questions reach the
log. Trace span attributes do carry the full request URL (userinfo redacted); see
[configuration](configuration.md#opentelemetry-metrics-and-traces).

The delegated half is `record_recommendation_outcome`, `get_consent`, and `set_consent`. They
act for a collector, so they need a credential, and `GROOVEMAP_CATALOG_APP_TOKEN` is the only
way to supply one: `app_lifespan` reads it once at startup, no tool accepts it as an argument,
and no tool can reach the environment. With the variable unset, or with it set but `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS` not `on`, the server does not offer
those three tools at all (`app_lifespan` withdraws them before answering any request), and
their handlers still return a `delegation not configured` error without making a request. That
is the safe default: an operator opts a deployment into delegation rather than out of it.
The same token also signs `nlq_query`, which a new question needs, so the token alone cannot
offer the writes: they need their own explicit choice, `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on` (refused at startup without a
token). `get_consent` is behind the same choice: it is a read, but of the token owner's private
decisions. Upgrading a deployment that has a token and relied on these tools needs that setting;
the server logs one startup line naming the withheld tools and the setting.

Catalog text and NLQ answers flow back into the same assistant that can call `set_consent`, so
text planted in the catalog could ask the assistant to grant consent. The server does not rely
on the assistant to refuse. It asks the collector to confirm each grant through MCP form
elicitation and sends the grant only on an explicit yes. A client that cannot ask the collector
cannot grant consent through this server. The tools' MCP annotations mark `set_consent` and
`record_recommendation_outcome` as writes. `nlq_query` is not marked read-only either, because a
new question spends the token owner's daily allowance and a global daily budget; every other
tool is read-only, so a client can also ask before a write or refuse it. The bearer header goes
only to the delegated routes and to `/api/nlq/query`, and the token is never logged, never echoed in an error, and never
returned to the agent.

Erasure and export are deliberately absent from the tool surface even though the promoted
contract carries their routes. Destroying an account's data or exporting all of it is a
session-only right that a person exercises for themselves; a delegated credential must not be
able to do either, so no tool offers it.

`catalog-api` owns route authentication and authorization, the scopes the app token is
granted, rate limiting, and data-access policy; `mcp-server` must not bypass those controls
with direct database access.

Secrets, private endpoints, generated client configuration, and machine-specific paths
must not be committed. Production values and secret injection belong to `deployment`.

See [configuration](configuration.md), [architecture](architecture.md), and the public
[GrooveMap logging emoji convention](https://github.com/groovemap-music/.github/blob/main/docs/emoji-guide.md).
