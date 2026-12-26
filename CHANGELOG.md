# Changelog

All notable changes to this project will be documented here by Commitizen.

## v0.4.0 (2026-12-25)

### Release notes

#### Breaking changes

These changes need action from existing deployments and callers. Each item says what to do.

- **Streamable HTTP needs a bearer token off loopback.** A bind to any address other than loopback
  requires `MCP_HTTP_TOKEN` or `MCP_HTTP_TOKEN_FILE`, and the server refuses to start without one. The
  image binds `0.0.0.0`, so the image refuses to start without a token. Set one, send
  `Authorization: Bearer <token>` from every client, and list a reverse proxy's public host in
  `MCP_ALLOWED_HOSTS` (and its origin in `MCP_ALLOWED_ORIGINS`). `GET /health` needs no token.
- **Delegated tools are withdrawn without a delegated token.** `get_consent`, `set_consent` and
  `record_recommendation_outcome` are no longer listed unless `GROOVEMAP_CATALOG_APP_TOKEN` is set.
  Set the token, or stop calling those tools.
- **`set_consent` grants only after the client confirms.** A grant asks the person through MCP form
  elicitation and is sent to the collector only when they accept. A decline, a cancel, a "no", or a
  client without form elicitation grants nothing. Revocations are not asked about, so use an
  elicitation-capable client to grant consent.
- **Out-of-range numbers are refused, not clamped.** `limit` must be from 1 to 100 and `max_depth` from
  1 to 10. Before, these were silently clamped. A value outside the range now returns an error.
- **Discogs ids must be whole numbers.** `artist_id`, `label_id` and `release_id` must be a whole number
  from 1 to 9223372036854775807, given as a number or as at most 19 ASCII digits. Before, any string
  went to the Catalog API. Send the numeric id.
- **Route values that name nothing, or contain `/`, are refused.** An empty or blank value, `.` or `..`
  is refused before any request is sent. A value containing `/` is refused with an error that says so,
  not reported as "not found". Use an identifier or name without `/`; `find_path` and `get_trends`
  accept such names as query parameters.
- **Arguments over their caps are refused.** Each free-text and list argument has a cap, published in
  its input schema. A Catalog API reply over 1 MiB is also refused. Narrow the request.
- **`record_recommendation_outcome` refuses blank ids.** `impression_id` and `item_id` must not be blank.
  Before, an empty id was posted.
- **The command line rejects unknown options and transports.** An unknown option, or an unknown
  `--transport` value, exits with status 2 instead of starting stdio. `--help` and `--version` print and
  exit 0 without starting a server. Fix any launcher that passes extra arguments.

#### Other changes

- Every tool now carries MCP annotations: the catalog reads and `get_consent` are read-only, `set_consent`
  is a destructive write, and `record_recommendation_outcome` is an additive write.
- Tool failures return MCP error results that say why, instead of a generic failure.
- Telemetry shutdown is bounded by `GROOVEMAP_TELEMETRY_SHUTDOWN_TIMEOUT` (default 2 seconds), so a
  collector that is down no longer holds a finished session open.
- The source distribution ships only an explicit allow list of files.

### Fix

- **audit**: exclude the local commitizen rule from the audit export
- **tests**: open Justfile by its tracked name in the smoke test
- **security**: reject a bare carriage return in workflow files read by the automation pin check
- **build**: ship py.typed so the Typing :: Typed claim is true
- **tools**: publish argument rules in the input schemas and refuse bad arguments readably
- **build**: restrict the sdist to an explicit allow list and check it
- **cli**: parse arguments with argparse so --help, --version and bad transports do not start a server
- **telemetry**: bound the exit flush when the collector is down
- **release**: read the version from commit subjects, and reject an empty release
- **catalog-api**: name the endpoint and what came back when a reply is not a JSON object
- **tools**: say what each tool takes, limits and returns, and list the valid medium ids
- **onboarding**: get a stranger from the README to a first answer
- **audit**: audit the hashed lock export and guard the lock against orjson
- **transport**: serve Streamable HTTP through a published port behind a required bearer token
- **tools**: refuse empty, blank, `.` and `..` route segment values
- **tools**: mark writes, offer delegated tools only with a token, and confirm consent grants
- **server**: mask credentials in the logged Catalog API base URL
- **tools**: send failures as MCP error results with the real reason
- **tools**: bound every tool's arguments and the Catalog API reply
- **tools**: refuse slash values instead of reporting a false not-found
- **packaging**: promote patched JSON runtime metadata (#26)
- **packaging**: promote patched runtime and exact wheel install
- **security**: replace vulnerable JSON codec with patched compatibility bridge

## v0.3.0 (2026-12-01)

### Release notes

The `ghcr.io/groovemap-music/mcp-server` image is now released as one multi-platform index for
`linux/amd64` and `linux/arm64`, so arm64 hosts run it without emulation. This release publishes
that image index, and its release workflow attests the index itself. Operators should pin the index
digest, not a per-platform digest, so that each host pulls its own platform from one reference.

The shared libraries `groovemap-runtime` and `groovemap-agent-tools` now come from `python-libraries`
at `c440b6f`, moved from `2d7b1a5`. Operators will see no change in this server: its tools, settings,
environment variables, and exported metric names and buckets are unchanged. The range's
PostgreSQL pool, Neo4j driver, RabbitMQ delivery, Valkey, and logging changes, including the
seconds-scale buckets for the database and messaging duration histograms, are in code this
server does not run.

### Feat

- **search**: expose optional country filter on the search tool
- **tools**: document and protect release company credits

### Fix

- **build**: match the isolated Docker config shape and verify buildx first
- **build**: keep the operator's buildx plugin when the Docker config is isolated
- **telemetry**: give groovemap.mcp.tool.duration seconds-scale buckets
- **deps**: move groovemap-runtime and agent-tools to python-libraries c440b6f
- **search**: note that releases without a country still match
- **search**: state that country filters releases only
- **deps**: upgrade msgpack past CVE-2026-114613
- **deps**: upgrade filelock to 4.2.1 past CVE-2026-112940
- **deps**: upgrade certifi and opentelemetry past PYSEC-2026-4320 and CVE-2026-114603
- **deps**: update urllib3 to 2.8.0 (#8)

## v0.2.2 (2026-09-15)

### Fix

- **release**: wrap bump-preview in the shared tolerant Commitizen script

## v0.2.1 (2026-09-15)

### Fix

- **changelog**: drop the legacy epic reference the docs gate rejects

## v0.2.0 (2026-09-15)

### Feat

- **tools**: add lookup_release
- **tools**: add record_recommendation_outcome, get_consent, and set_consent
- **adapter**: add the optional delegated app token boundary
- **telemetry**: adopt wave-2 tracing, runtime metrics, and the event-loop monitor
- **tools**: add a media filter to search and document media in release details
- **telemetry**: record OTEL metrics for every MCP tool and Catalog API call
- establish GrooveMap MCP server repository
- remove the Digger feature entirely (#374)
- **api**: Discogs OAuth callback flow (no more PIN copy/paste) (#373)
- **neo4j-tls**: configurable client-side Neo4j Bolt TLS (#74) (#354)
- **digger**: M3 Layer E — perf tests, docs, deployment wiring, E2E smoke (completes M3) (#353)
- **digger**: M3 Layer D — MCP tools + agent eval suite (#352)
- **digger**: M2 Layer E — perf tests, optimizer docs, E2E smoke (completes M2) (#348)
- **digger**: M2 Layer C — scheduler + worker Redis publish (#346)
- **digger**: M1 integration + docs — compose/justfile, perftest, smoke, scraping policy (#343)
- redesign Ask as global pill with agent-driven UI actions (#304)
- add MusicBrainz release-group support (#230)
- Collaboration Network — artist connection graph and centrality (#220)
- Admin Dashboard Phase 4 — unified identity and audit log (#139) (#211)
- password reset flow and TOTP two-factor authentication (#190) (#210)
- Natural Language Graph Queries — conversational access to the knowledge graph (#203) (#209)
- **admin**: admin dashboard phase 1 — auth, extraction history, trigger, DLQ purge (#104) (#136)
- MCP server — expose knowledge graph to AI assistants (#124)
- artist collaborators panel and genre/style tree (#84) (#169)
- **collection**: add gap analysis for labels, artists, and pressings (#96)
- **api**: migrate SnapshotStore from in-memory dict to Redis (#55) (#78)
- **security**: Docker Compose runtime secrets via _FILE convention (#77)
- Discogs user integration — authenticate, sync collection & wantlist (#66)
- **schema-init**: add one-shot schema initialiser service

### Fix

- **ci**: use public python libraries
- **publication**: advance private archive boundary
- **ci**: allow injected library image input
- security & config/deploy hardening — 5 bug-hunt findings (batch:p2-security-config) (#459)
- P1 release blockers — 9 bug-hunt findings (batch:p1-release-blockers) (#458)
- **api**: build the password reset link from an absolute APP_BASE_URL (#445)
- **deps**: CVE-2026-69247, full dependency refresh, and cooldown policy (#447)
- deployment portability & config correctness — 6 bug-hunt findings (batch:deploy-config) (#439)
- insights/Neo4j performance failures — P1 rarity timeout + 4 related (batch:insights-perf) (#435)
- deep bug-hunt 2026-07-19 — land all 72 P0/P1/P2 fixes (#420)
- **postgres**: right-size pools & bound brainztableinator concurrency to fit shared PgBouncer cap (#396)
- **config**: accept host:port in POSTGRES_HOST (pooler support) (#393)
- **common**: support REDIS_PASSWORD for authenticated Redis connections (#357)
- comprehensive bug fixes across all services — round 21 (#262)
- comprehensive bug fixes and documentation updates — round 17 (#258)
- comprehensive bug fixes across all services — round 14 (#254)
- comprehensive bug fixes across all services — round 13 (#252)
- comprehensive bug fixes across all services — round 12 (#251)
- comprehensive bug fixes across all services — round 9 (#248)
- comprehensive bug fixes across all services — round 4 (#243)
- comprehensive bug fixes across all services — round 2 (#235)
- comprehensive bug fixes across all services (#233)
- ensure database count parity with post-extraction cleanup (#106)
- **explore**: resolve gap analysis bugs in info panel
- **config**: accept plain hostnames for NEO4J_HOST, POSTGRES_HOST, REDIS_HOST
- **config**: rename *_ADDRESS to *_HOST across entire codebase
- **config**: rename REDIS_URL→REDIS_ADDRESS and RABBITMQ_HOST→RABBITMQ_ADDRESS
- **config**: use username/USERNAME consistently across all secrets
- **config**: rename rabbitmq_pass secret to rabbitmq_password
- **security**: resolve all Semgrep blocking findings (closes #80) (#81)
- **security**: harden API against issue #71 findings (#73)

### Refactor

- **ci**: normalize validation recipes
- **server**: separate composition concerns
- **common**: split versioned Python libraries
- **rabbitmq**: replace topic exchange with per-data-type fanout exchanges (#105)
- remove curator service (dead code after sync migration)
- rename rustextractor to extractor
- remove pyextractor and discovery services
