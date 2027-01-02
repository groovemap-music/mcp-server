# GrooveMap MCP server

`mcp-server` presents the GrooveMap music catalog as
[Model Context Protocol (MCP)](https://modelcontextprotocol.io/) tools, so an AI assistant
or other MCP client can search and read the catalog. All thirteen catalog tools only read the catalog; a new `nlq_query` question also spends an allowance (see the tool table).
A deployment that configures delegation adds three tools that act for the collector, and two
of them write: they record recommendation outcomes and grant or revoke consent. Each tool's
MCP annotations say whether it reads or writes. It translates MCP tool calls into HTTP
requests to the separately deployed
[`catalog-api`](https://github.com/groovemap-music/catalog-api); it never connects directly
to a database.

It is for developers who connect an MCP client to GrooveMap and for contributors to this
adapter. You need Python 3.14 (installed by `mise`), [`mise`](https://mise.jdx.dev/),
[`just`](https://just.systems/), and a running Catalog API (see [Get a Catalog API](#get-a-catalog-api)).

This package is not installable with `pip install` yet: its two framework libraries,
`groovemap-agent-tools` and `groovemap-runtime`, are pinned to a commit of
[`python-libraries`](https://github.com/groovemap-music/python-libraries) and are not on PyPI,
so a built wheel cannot resolve them, and `uvx` cannot run it. Use the published image
([below](#run-the-published-image)) or run it from a checkout. It supports Python 3.14
only (`Requires-Python: >=3.14,<3.15`), so a newer system `python3` does not work: use the one
`mise` installs.

```mermaid
flowchart LR
    Client["MCP client"] -->|"stdio or Streamable HTTP"| Server["mcp-server"]
    Server -->|"HTTP /api/*"| API["catalog-api"]
```

This repository is licensed under the [MIT License](LICENSE).

## Tools

Thirteen tools read the catalog:

| Tool | Purpose |
| --- | --- |
| `search` | Search artists, labels, masters, and releases |
| `get_artist_details` | Read an artist and its catalog relationships |
| `get_label_details` | Read a label and its release count |
| `get_release_details` | Read release metadata |
| `get_genre_details` | Read genre metadata |
| `get_style_details` | Read style metadata |
| `find_path` | Find a shortest path between graph entities |
| `get_trends` | Read an entity's release timeline |
| `get_graph_stats` | Read graph-wide entity counts |
| `get_collaborators` | Read an artist collaboration network |
| `get_genre_tree` | Read the genre/style hierarchy |
| `nlq_query` | Ask a natural-language graph question. Without `GROOVEMAP_CATALOG_APP_TOKEN` (with the `nlq:query` scope) only questions already in the public cache are answered; a new question needs the token and spends its owner's daily allowance, so the tool is not marked read-only |
| `lookup_release` | Resolve a barcode, catalogue number, or matrix inscription to a release |

Three more tools act for the collector (the person whose account is in use) rather than
reading the catalog. They are offered only when the deployment configures a delegated app
token and sets `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on`; otherwise the server lists only the thirteen catalog tools:

| Delegated tool | Purpose |
| --- | --- |
| `record_recommendation_outcome` | Report what the collector did with a recommendation |
| `get_consent` | Read the collector's current consent decisions |
| `set_consent` | Grant or revoke consent for one purpose; a grant is confirmed with the collector first |

Erasure and export are not tools. They are session-only rights the collector exercises for
themselves; see [transports and security](docs/security.md).

The [tool reference](docs/tools.md) documents inputs, Catalog API routes, and validation.

## Get a Catalog API

The server holds no catalog data; every tool call is an HTTP request to a
[`catalog-api`](https://github.com/groovemap-music/catalog-api). There is no hosted endpoint to
borrow. Start your own with the quick start in the
[`deployment`](https://github.com/groovemap-music/deployment) repository, which brings up
`catalog-api` with its data stores, and note the URL it listens on (`http://localhost:8004` is
this server's default `API_BASE_URL`). If nothing answers there, the server logs
`⚠️ Catalog API did not answer` at startup and every tool returns
`API request failed: All connection attempts failed`.

## Run the published image

Each version tag publishes `ghcr.io/groovemap-music/mcp-server`. You need only Docker and a
reachable Catalog API, not a checkout, `mise`, `just` or `uv`. Replace `<tag>` with a published
tag of that package. Inside a container `localhost` is the container itself, so reach a Catalog
API on your machine as `http://host.docker.internal:8004`; on Docker Engine for Linux that name
does not resolve by itself, so add `--add-host=host.docker.internal:host-gateway` to the `docker run`.

For a client that launches the server as a subprocess (stdio), the client runs this and speaks
MCP over its stdin and stdout; `-i` keeps stdin open:

```bash
docker run --rm -i \
  -e API_BASE_URL=http://host.docker.internal:8004 \
  ghcr.io/groovemap-music/mcp-server:<tag> --transport stdio
```

For Streamable HTTP, the image binds every interface inside the container, so it refuses to
start without a bearer token. Make a token file once (the value never passes through your
shell history), then mount it as a secret and publish the port on loopback only:

```bash
mkdir -p "$HOME/.config/groovemap"
(umask 077 && head -c 32 /dev/urandom | base64 | tr -d '=+/\n' > "$HOME/.config/groovemap/mcp-http-token")

docker run --rm -p 127.0.0.1:8000:8000 \
  --mount type=bind,source="$HOME/.config/groovemap/mcp-http-token",target=/run/secrets/mcp_http_token,readonly \
  -e MCP_HTTP_TOKEN_FILE=/run/secrets/mcp_http_token \
  -e API_BASE_URL=http://host.docker.internal:8004 \
  ghcr.io/groovemap-music/mcp-server:<tag>
```

The server is then at `http://127.0.0.1:8000/mcp` (send `Authorization: Bearer <the token in
that file>`), with `GET /health` needing no token. The container runs as uid 1000, so on a Linux
host keep the file at `0600` and give it to that user with `sudo chown 1000 "$HOME/.config/groovemap/mcp-http-token"`;
do not make it readable by everyone. (Docker Desktop needs no change.) To pass a
token as an environment variable instead, `export MCP_HTTP_TOKEN` in your shell from a
password manager or `read -rs MCP_HTTP_TOKEN` and use `-e MCP_HTTP_TOKEN` with no value, so
Docker takes it from your environment. `GROOVEMAP_CATALOG_APP_TOKEN` is passed the same way.
[Configuration](docs/configuration.md) lists every setting.

## Run locally

Install the pinned tools and environment, then check the link to your Catalog API with the
smoke test. It starts the server over stdio, sends `initialize`, calls `get_graph_stats`, and
prints `PASS` or `FAIL`:

```bash
mise install
just setup
API_BASE_URL=http://localhost:8004 just smoke
```

Once it prints `PASS`, run the server:

```bash
API_BASE_URL=http://localhost:8004 uv run groovemap-mcp
```

The default transport is `stdio`, which is appropriate when an MCP client launches the
server as a subprocess. Streamable HTTP can be selected explicitly for a local integration
test:

```bash
API_BASE_URL=http://localhost:8004 uv run groovemap-mcp --transport streamable-http
```

Streamable HTTP binds `127.0.0.1:8000` and serves MCP at `/mcp` and a liveness check at
`GET /health`. `MCP_HOST`, `MCP_PORT`, `MCP_ALLOWED_HOSTS`, and `MCP_ALLOWED_ORIGINS` change
the bind and the Host and Origin headers it accepts. `MCP_HTTP_TOKEN` (or
`MCP_HTTP_TOKEN_FILE`) sets a bearer token that every request except `GET /health` must
present; a bind other machines can reach refuses to start without one. The image sets
`MCP_HOST=0.0.0.0` so a published port reaches it, and therefore needs the token. This
repository provides no TLS or ingress configuration; see
[configuration](docs/configuration.md#streamable-http-bind) and
[transport and security boundaries](docs/security.md) before designing a hosted deployment.

Example local client configuration:

```json
{
  "mcpServers": {
    "groovemap": {
      "command": "uv",
      "args": [
        "--project",
        "/absolute/path/to/mcp-server",
        "run",
        "groovemap-mcp"
      ],
      "env": {
        "API_BASE_URL": "http://localhost:8004"
      }
    }
  }
}
```

Replace `/absolute/path/to/mcp-server` with a stable absolute path to this checkout. The
client can then launch the project entry point without depending on shell activation or a
global package installation.

Do not commit generated client configuration when it contains credentials or
machine-specific paths. See [configuration](docs/configuration.md) and
[transport and security boundaries](docs/security.md) before exposing the server beyond a
local process boundary.

The authentication boundary is mostly outside this adapter. The catalog tools other than
`nlq_query` send no Catalog API credential and this repository configures no hosted ingress
protection, so keep both hops within a trusted boundary unless `deployment` supplies those
controls.

Two things carry a `catalog-api` app token, read once at startup from
`GROOVEMAP_CATALOG_APP_TOKEN`. `nlq_query` sends it on `/api/nlq/query` (scope `nlq:query`):
without a token only publicly cached questions are answered. The three delegated tools send
it on their routes, and the collector they act for mints it with the scopes `activity:write`,
`consent:read`, and `consent:write`. The token alone signs `nlq_query` only. The three delegated
tools (`get_consent` reads the token owner's private data, so it is included) are offered only
when you also set `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on`; the server refuses to start with that setting and no
token, or with a value other than on/off. With a token and the setting unset the server logs one
line naming the withheld tools and this setting. Everything else is unaffected. `set_consent` asks the collector, through the MCP client, to confirm every grant
before sending it. The producer must accept scoped app tokens on the activity and consent
routes, which `catalog-api` does from `v0.2.0`; configure the token only against such a
producer. Erasure and export are session-only rights and are exposed as no tool
at all. The [configuration guide](docs/configuration.md#delegated-app-token) covers minting,
the scopes, and the producer requirement; see
[ADR 0010](https://github.com/groovemap-music/design/blob/main/docs/adr/0010-first-party-events-consent-and-deletion.md)
in the `design` repository for the model behind them.

## Observability

The server pushes OpenTelemetry metrics and traces over OTLP/HTTP when
`OTEL_EXPORTER_OTLP_ENDPOINT` is set; with it unset, telemetry is a no-op and the server
behaves exactly as it does today. Neither signal can fail startup or a tool call, and the exit
path force-flushes both providers so even a short stdio session exports what it recorded. That
flush waits at most `GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` seconds (default `2`), so a collector
that is down delays exit by that long and prints one line, not a retry log.

Every tool call increments `groovemap.mcp.tool.calls` with `{tool, outcome}` and records
`groovemap.mcp.tool.duration` with `{tool}`. The adapter handler runs inside an
`mcp.tool {tool}` span with `{tool, outcome}`; on a real MCP request that span is a child of
the SDK's `tools/call {tool}` server span. Catalog API requests are instrumented via
`instrument_httpx`, so each request is a child of the adapter span and carries
`traceparent` into `catalog-api`.

`setup_telemetry` also adds standard process metrics (CPU, memory, threads, file
descriptors, context switches, and garbage collection). The lifespan starts
`start_event_loop_monitor()`, which samples `groovemap.runtime.event_loop.lag` for both
transports.

See [configuration](docs/configuration.md#opentelemetry-metrics-and-traces) for the
environment variables and the full span and metric list.

## Develop

```bash
mise install
just setup
just check
```

The stable repository interface is:

- `just setup` — install the locked environment.
- `just check` — run the complete local pre-merge gate.
- `just smoke` — with `API_BASE_URL` set, `initialize` and call `get_graph_stats`, then print
  `PASS` or `FAIL`.
- `just test` — run the MCP adapter suite with coverage.
- `just coverage` — run the same coverage recipe used by CI.
- `just protocol-check` — verify the exported MCP tool surface and Catalog API
  compatibility.
- `just docs-check` — validate public documentation links, required content, and diagram
  fences.
- `just automation-check` — validate workflows and their recipe contract.
- `just secret-scan` — scan Git history and the working tree with Gitleaks.
- `just build` — build the wheel and source distribution.
- `just image` — build and inspect the local `mcp-server:local` Streamable HTTP image.
- `just audit` — scan the locked dependencies for known vulnerabilities.
- `just release-dry-run` — generate checksums, SBOM, notices, and provenance without
  publishing.

Pull requests, including Dependabot pull requests, run the same required CI graph. Weekly
scheduled validation exercises that graph against newly disclosed dependency issues. Version
tags are the only release trigger; they retain attested package artifacts and publish the
repository-named `ghcr.io/groovemap-music/mcp-server` image as one multi-platform index for
`linux/amd64` and `linux/arm64`, with each platform built on a native runner.

The framework-neutral `groovemap-agent-tools` dependency is owned by
[`python-libraries`](https://github.com/groovemap-music/python-libraries/tree/main/agent-tools).
The [development guide](docs/development.md) explains the repository boundary and contract
promotion workflow.

## Documentation

- [Documentation index](docs/README.md)
- [Architecture and ownership](docs/architecture.md)
- [Tool reference](docs/tools.md)
- [Configuration](docs/configuration.md)
- [Transports and security](docs/security.md)
- [Development](docs/development.md)
- [Release compliance](docs/release-compliance.md)
- [GrooveMap logging emoji convention](https://github.com/groovemap-music/.github/blob/main/docs/emoji-guide.md)

Hosted topology, credentials, network policy, and image rollout belong to the
[`deployment`](https://github.com/groovemap-music/deployment) repository.
