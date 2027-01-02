# MCP server architecture

The `mcp-server` repository adapts GrooveMap's HTTP catalog interface to Model Context
Protocol tools. It deliberately has no direct Neo4j, PostgreSQL, RabbitMQ, or Valkey
access.

```mermaid
flowchart LR
    Client["MCP client"] -->|"stdio or Streamable HTTP"| Transport["transport dispatch"]
    Transport --> Root["server composition and lifespan"]
    Root --> Registry["tool registration and telemetry"]
    Registry --> Routing["argument policy and route choice"]
    Routing -->|"HTTP GET/POST"| Adapter["Catalog API adapter"]
    Adapter --> API["catalog-api boundary"]
    Adapter -. "checked by just contract-check" .-> Contract["promoted routes v1"]
    Routing -. "installed package" .-> Tools["groovemap-agent-tools"]
```

## Request path

1. An MCP client invokes one of the server's tools: the thirteen catalog tools, plus the
   three delegated tools when the deployment configures a delegated app token.
2. The MCP SDK validates the generated input schema, then `tool_routing` applies the
   adapter's value policy, including a per-tool cap on every free-form string argument, and
   selects a promoted Catalog API v1 route.
3. The catalog routes are public, no-token Catalog API routes, except that `nlq_query` and
   the three delegated tools carry a scoped app token supplied by configuration; erasure and export are never
   exposed as tools. `catalog-api` applies route validation, rate limiting, query
   semantics, and persistence policy.
4. The server streams the Catalog API reply, reads at most 1 MiB of it, and returns the JSON
   result once, as the compact text content of the MCP tool result, capped at 256 KiB (`GROOVEMAP_MCP_MAX_RESULT_BYTES`) (no `structuredContent` copy).
   A longer reply, a refused argument, and transport and upstream failures are returned as
   `{"error": ...}` objects in a tool result whose `isError` is set (see
   [failure results](tools.md#failure-results)).

The promoted contract under [`contracts/catalog-api/mcp-server/v1`](../contracts/catalog-api/mcp-server/v1)
is the compatibility boundary. [`routes.json`](../contracts/catalog-api/mcp-server/v1/routes.json)
is version 1 and records every operation `catalog-api` publishes for this consumer,
including the erasure, export, release-fit, and copy-observation routes no tool exposes;
twelve of them back the sixteen tools.
[`source.json`](../contracts/catalog-api/mcp-server/v1/source.json) pins the `catalog-api`
producer repository and commit plus the routes digest; the file is the producer's, byte for
byte. `just contract-check` verifies the digest and version, and for every request the adapter
sends: that its route is promoted, that it uses the promoted method, and that each query
parameter name is one the route declares. Names the producer serves but does not declare yet
wait in the script's `AWAITING_PRODUCER` table, which fails once the contract declares an entry
or the adapter stops sending it. `just protocol-check` also verifies the exported MCP names and
input schemas, and `tests/test_wire.py` drives the real server over stdio and Streamable HTTP
against a loopback HTTP stand-in built from `routes.json`.

## Ownership

- `mcp_server.server` is the composition root. It brackets the telemetry lifecycle,
  constructs the instrumented HTTP client, creates `MCPServer`, and
  re-exports the established public entry points.
- `mcp_server.transport` parses the supported CLI flags and dispatches the selected MCP
  SDK transport, preserving `stdio` as the fallback. For Streamable HTTP it reads the
  `MCP_*` settings, refuses a non-loopback bind without a bearer token, wraps the SDK app in
  the bearer-token check, keeps DNS rebinding protection on for every bind, owns the
  `GET /health` route, and serves the app under uvicorn, whose own log records (startup and access lines) go through the server's one log format on stderr.
- `mcp_server.registration` binds the stable ordered handler set to MCP, applies
  tool-level instrumentation, and sends a handler's `{"error": ...}` result as an MCP error
  result (`isError` set).
- `mcp_server.tool_routing` owns tool descriptions, argument validation, and route choice.
- `mcp_server.catalog_api` owns Catalog API request/response adaptation, HTTP error
  mapping, and the one place that decides whether a request carries the delegated app
  token. The token reaches it from the lifespan state and never from a tool argument.
- `mcp_server.telemetry` owns adapter tool metrics and handler spans. Runtime telemetry setup, HTTP
  instrumentation, and shutdown remain at the composition root.
- `mcp_server.telemetry_exit` bounds the exit-time telemetry flush by
  `GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT`, so a collector that is down cannot hold a finished
  session open, and reduces the SDK's retry warnings to one stderr line.
- [`python-libraries`](https://github.com/groovemap-music/python-libraries/tree/main/agent-tools)
  owns framework-neutral `groovemap-agent-tools` behavior shared with other consumers.
- [`catalog-api`](https://github.com/groovemap-music/catalog-api) owns HTTP route policy,
  including authentication and authorization where a route implements them. It decides what
  the delegated app token is allowed to do; this adapter only presents it.
- [`deployment`](https://github.com/groovemap-music/deployment) owns hosted topology,
  ingress authentication, credentials, network policy, and image rollout.

`catalog-api` internals and database implementation deliberately stop at the boundary node
in the diagram. This repository consumes published HTTP routes and installed packages; it
does not import another repository's source tree or require a sibling checkout at runtime.

See the [tool reference](tools.md), [transport and security boundaries](security.md), and
[documentation index](README.md).
