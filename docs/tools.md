# MCP tool reference

The server has sixteen tools: thirteen that read the catalog and three that act for the
collector. It offers the three only when `GROOVEMAP_CATALOG_APP_TOKEN` is set and `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS=on`; without both,
`tools/list` returns the thirteen catalog tools alone. The MCP SDK derives the input schemas from the typed handlers in
`mcp_server.tool_routing`; injected `ctx` is never exposed as an input, and neither is the
delegated app token. All data operations use the promoted Catalog API v1
[route contract](../contracts/catalog-api/mcp-server/v1/routes.json), whose
[provenance record](../contracts/catalog-api/mcp-server/v1/source.json) pins the producer
revision and digest.

## Catalog tools

| MCP tool | Required schema fields | Optional schema fields and defaults | Catalog API operation |
| --- | --- | --- | --- |
| `search` | `query: string` | `types: string = "artist,label,master,release"`; `media: list[string] \| null = null`; `country: list[string] \| null = null`; `limit: integer = 20` | `GET /api/search` |
| `get_artist_details` | `artist_id: integer \| string` | none | `GET /api/node/{node_id}?type=artist` |
| `get_label_details` | `label_id: integer \| string` | none | `GET /api/node/{node_id}?type=label` |
| `get_release_details` | `release_id: integer \| string` | none | `GET /api/node/{node_id}?type=release` |
| `get_genre_details` | `genre_name: string` | none | `GET /api/node/{node_id}?type=genre` |
| `get_style_details` | `style_name: string` | none | `GET /api/node/{node_id}?type=style` |
| `find_path` | `from_name: string`; `from_type: artist \| genre \| label \| style`; `to_name: string`; `to_type: artist \| genre \| label \| style` | `max_depth: integer = 10` | `GET /api/path` |
| `get_trends` | `name: string` | `entity_type: artist \| genre \| label \| style = "artist"` | `GET /api/trends` |
| `get_graph_stats` | none | none | `GET /api/graph/stats` |
| `get_collaborators` | `artist_id: integer \| string` | `limit: integer = 20` | `GET /api/collaborators/{artist_id}` |
| `get_genre_tree` | none | none | `GET /api/genre-tree` |
| `nlq_query` | `query: string` | none | `POST /api/nlq/query` |
| `lookup_release` | `provider: barcode \| catalog_number \| matrix`; `value: string` | none | `GET /api/lookup/{provider}/{value}` |

## Delegated tools

These three act for the collector, so each one carries the delegated app token described in
[transports and security](security.md#catalog-api-authentication-boundary). With
`GROOVEMAP_CATALOG_APP_TOKEN` unset, or `GROOVEMAP_MCP_ENABLE_DELEGATED_TOOLS` not `on`, the server withdraws them at startup, before it answers any
request, so a client never sees them. The handlers still refuse with
`{"error": "delegation not configured", ...}` and make no request if they are reached some other
way, so an unconfigured deployment never reaches the API with an unauthenticated write.

| MCP tool | Required schema fields | Optional schema fields and defaults | Catalog API operation |
| --- | --- | --- | --- |
| `record_recommendation_outcome` | `impression_id: string`; `item_id: string`; `outcome: opened \| saved \| dismissed \| hidden` | none | `POST /api/activity/events` |
| `get_consent` | none | none | `GET /api/user/consent` |
| `set_consent` | `purpose: product_analytics \| model_training`; `granted: boolean` | none | `PUT /api/user/consent/{purpose}` |

- `record_recommendation_outcome` sends `event_type` as `recommendation.<outcome>` alongside
  the `impression_id` and `item_id` it was given. The published vocabulary also carries
  `recommendation.shown`, which is the impression itself rather than an outcome, so `shown`
  is not an accepted value here.
- `get_consent` returns every purpose in the vocabulary, including one nobody has acted on,
  which is reported as not granted rather than omitted.
- `set_consent` is idempotent in both directions; the response's `changed` field says whether
  this call was the one that moved the decision.
- A `set_consent` grant (`granted: true`) is confirmed with the collector before anything is
  sent. The request to grant can come from text the assistant read, such as a catalog entry or
  an NLQ answer, rather than from the collector, so the server asks the collector through the
  client with MCP form elicitation: "An assistant is asking to grant GrooveMap consent for
  '<purpose>' on your account", answered with a boolean `grant`. Only an accepted `grant: true`
  sends the `PUT`. A decline, a cancel or `grant: false` returns
  `consent not granted: the collector did not confirm it` and changes nothing. A client that
  has not declared form elicitation gets
  `consent not granted: this client cannot ask the collector to confirm it`, also with nothing
  sent. A revocation (`granted: false`) is not asked about. The SDK sends the question in the
  form the negotiated protocol uses: an `elicitation/create` request during the call before
  `2026-07-28`, and an `InputRequiredResult` the client answers and retries from `2026-07-28`.
- `record_recommendation_outcome` refuses an `impression_id` or `item_id` that is empty or only
  whitespace (`Invalid impression_id: must not be empty`) and records nothing.
- Erasure and export have promoted routes but no tool. They are session-only rights, and a
  delegated credential must not be able to exercise either.

## Validation behavior

- Every tool's input schema in `tools/list` carries its rules: each closed set (`from_type`,
  `to_type`, `entity_type`, `provider`, `outcome`, `purpose`) is an `enum`, `limit` (1–100) and
  `max_depth` (1–10) are integer ranges, and each schema sets `additionalProperties: false`.
  A call that breaks a rule is refused before any request, as an error result in the same
  `{"error", "detail"}` shape the tools use for every refusal, naming the argument, the rule and
  the allowed values, for example
  `Invalid limit: must be a whole number from 1 to 100` or
  `Invalid provider: must be one of barcode, catalog_number, matrix`. An argument the tool does
  not take (`evil: 1`) is refused the same way, `Unknown argument(s): evil. get_artist_details
  accepts only: artist_id`, rather than dropped without a word.
- Search types are limited to `artist`, `label`, `master`, and `release` (any case, comma
  separated; the schema carries the rule as a `pattern`); an empty `types` string selects all
  four. A `limit` outside 1–100 is refused, not clamped. The producer rejects search
  queries shorter than three characters with a 422; that constraint is not encoded in the
  MCP input schema, and the producer's reason comes back in the error
  (`API returned HTTP 422: q: String should have at least 3 characters`).
- `search`'s optional `media` filter takes a list of family or medium ids from the ADR 0007
  canonical media taxonomy (the shared vocabulary for vinyl, tape, CD, and other formats) (see [Media filter and block](#media-filter-and-block)). An id the
  taxonomy does not define returns an error naming the unknown ids and the valid families,
  instead of an empty result set that reads as "no such records".
- A `search` or `nlq_query` `query`, a `get_trends` `name` and a `find_path` `from_name` or `to_name`
  that is empty or only whitespace is refused with `Invalid <name>: must not be empty or blank`
  and no request is sent. A value with spaces around text is sent as given.
- Path and trend entity types are limited to `artist`, `genre`, `label`, and `style` (any case);
  a path `max_depth` outside 1–10 is refused, not clamped.
- Artist, label, and release identifiers are Discogs ids, positive signed 64-bit integers. Each
  is accepted as a JSON number (`17199`) or as a string of at most 19 ASCII digits (`"17199"`,
  and `"007"` means `7`), and is sent as its canonical decimal string. Anything else, including
  a digit from another script (`"١٢٣"`), a superscript (`"²"`), an empty string, an overlong
  string, `0`, or `true`, is refused before any request.
- Genre and style names are URL-encoded before they become route segments, as is
  `set_consent`'s `purpose`.
- A genre name, style name, or lookup `value` that is empty, only whitespace, `.` or `..`
  (ignoring surrounding whitespace) is refused before any request with
  `Invalid <name>: must not be empty or blank` or `Invalid <name>: '..' is a path step, not a
  name`. As a route segment such a value names nothing: an empty one leaves a trailing `/`, and
  URL dot-segment normalization drops `.` or climbs one segment for `..`, so the request would
  reach a different route (`get_genre_details("..")` would have asked `GET /api`). Longer runs
  of dots, such as `...`, are ordinary segments and are sent.
- `lookup_release`'s `provider` is matched against `barcode`, `catalog_number`, and `matrix`
  (any case; the producer is sent the lower-case spelling) before any request; `value` is URL-encoded before it becomes a route segment. Both a value
  no alias carries and one whose alias points at no loaded release are returned by the
  producer as the same "no release found" 404, and its text comes back in the error
  (`API returned HTTP 404: No release found ...`).
- A genre name, style name, or lookup `value` that contains `/` (for example the genre
  `Funk / Soul`, `AC/DC`, or the catalogue number `ABC 123/45`) is sent whole, with the slash
  percent-encoded as `%2F`. The promoted contract declares `/api/node/{node_id:path}` and
  `/api/lookup/{provider}/{value:path}`, so the route receives the full value. An empty or
  blank value, or one with a `.` or `..` step in it (split on `/` and `\`), is refused before
  any request with an `Invalid ...` error, because it would drop or climb a route segment.
  `get_trends` and `find_path` send names as query parameters and carry slashes too.
  This needs a Catalog API whose node and lookup routes are `:path` routes (v0.19.0 or later). Against an
  older one, such a value gets a 404 that reads as "not found", where it used to be refused.
- `record_recommendation_outcome`'s `outcome` is matched case-insensitively against `opened`,
  `saved`, `dismissed`, and `hidden`, and `set_consent`'s `purpose` is matched exactly against
  the published consent vocabulary (`product_analytics` and `model_training`). Both are checked before the
  delegation check and before any request, so a value outside the vocabulary is an MCP error
  here rather than a 422 from the producer.
- Every free-form string argument has a per-tool length cap, checked before any request; a
  value over its cap returns an error naming the argument, its length, and the cap (the value
  itself is not echoed), with no request sent:

  | Arguments | Cap |
  | --- | --- |
  | `nlq_query` `query` | 500 characters (Catalog API refuses more) |
  | `search` `query`; `find_path` `from_name` and `to_name`; `get_trends` `name`; `get_genre_details` `genre_name`; `get_style_details` `style_name` | 500 characters |
  | `lookup_release` `value` | 200 characters |
  | `search` `media` and `country` | 64 entries of at most 100 characters each |
  | `search` `types` | 64 characters |
  | `record_recommendation_outcome` `impression_id` and `item_id` | 64 characters |
  | `find_path` `from_type` and `to_type`; `get_trends` `entity_type`; `lookup_release` `provider`; `record_recommendation_outcome` `outcome`; `set_consent` `purpose` | 32 characters |
  | `artist_id`, `label_id`, `release_id` | 19 characters |

- A Catalog API reply is streamed and read only up to 1 MiB (1,048,576 bytes, counted after
  content decoding). A longer reply is abandoned, and the tool returns
  `{"error": "API response exceeded the 1,048,576-byte limit", ...}` instead of any part of
  it. The largest promoted replies, such as the whole genre tree, are tens of kilobytes.
- A result is sent once, as compact JSON text with no padding, and the limit on what is sent is
  counted on that text: 256 KiB (262,144 bytes) by default, set with
  `GROOVEMAP_MCP_MAX_RESULT_BYTES` (a whole number of bytes, at least 1,024). A result over it is
  not sent in part; the tool returns `{"error": "Result too large: <n> bytes of JSON, over the
  <limit>-byte limit", "detail": ...}`; the `detail` names the tool's own arguments that shrink the answer (`limit`, `max_depth`, `types`, `media`, `country`) or says it has none. 256 KiB is roughly 65,000 tokens. A reply nested
  more than 500 levels deep (objects and lists together, counted by this server and not by the platform's JSON reader) is refused, the same on every platform, as `API returned a reply nested too deeply to read`, with its `route`. A reply 400 deep is sent.
- Only this adapter's own failures set `isError`. A good Catalog API reply that carries an
  `error` key of its own, even `null`, is data and is sent as a success.
- A new `nlq_query` question needs `GROOVEMAP_CATALOG_APP_TOKEN` with the `nlq:query` scope and
  spends its owner's daily allowance; without a token only publicly cached questions are answered.
- Every tool carries MCP tool annotations. The twelve catalog tools other than `nlq_query` and
  `get_consent` set `readOnlyHint: true`. `nlq_query` sets `readOnlyHint: false`,
  `destructiveHint: false`, `idempotentHint: false`: it changes nothing in the catalog, but a new
  question spends an allowance. `set_consent` is a write that replaces the previous decision
  (`readOnlyHint: false`, `destructiveHint: true`, `idempotentHint: true`).
  `record_recommendation_outcome` is a write that only appends (`readOnlyHint: false`,
  `destructiveHint: false`, `idempotentHint: false`: each call records another event). All
  sixteen set `openWorldHint: false`, because they reach only GrooveMap's own Catalog API.
  Annotations are hints a client may use to ask before a write; the server does not depend
  on them, and confirms consent grants itself.
- A result is sent once: as JSON text in the tool result's `content`. Tools publish no output
  schema and send no `structuredContent` copy of the same payload.
- Every failure, from a refused argument to a Catalog API outage, is an MCP error result;
  see [failure results](#failure-results).

## Failure results

A tool that fails sends a result with `isError` set, whose text content is a JSON object with
an `error` string, so a client can tell a failure from data and an agent can read what to
change. This covers argument refusals, `delegation not configured`, and every Catalog API
failure; the same JSON text a success would carry is kept, without a prefix. Catalog API
failures also name the request by `route`, its path without the configured `API_BASE_URL`
(which may carry credentials and is never echoed):

| Failure | `error` |
| --- | --- |
| A 4xx reply | `API returned HTTP <status>: <reason>`, where the reason is the producer's own `error` text, else its `detail` (a FastAPI validation list is rendered as `field: message`), cut to 500 characters. With no readable reason, `API returned HTTP <status>`. A `status` field carries the code. |
| A 5xx or other non-2xx reply | `API returned HTTP <status>`, with `status`. The body is not forwarded: it describes the producer's internals, not the request. |
| A timeout | `API request timed out: <cause>`, for example `the Catalog API sent no reply within 30 seconds` or `could not connect to the Catalog API within 30 seconds`. |
| A reply that is not JSON, such as a gateway's HTML page | `API returned a reply that is not JSON (<media type>)`. |
| A reply over 1 MiB | `API response exceeded the 1,048,576-byte limit`, with a `detail`. |
| Any other request failure, such as a refused connection | `API request failed: <reason>`, with any occurrence of the base URL masked as `<API_BASE_URL>`. |

`find_path` is not a failure when the Catalog API finds no path between two entities it knows.
The route answers `{"found": false, "length": null, "path": []}`, and the tool passes that on as a
normal result with a `reason`: the two are not connected within `max_depth`, and a larger
`max_depth` (at most 10) may find a path. An unknown name is the route's 404 and stays a failure
that names it (`API returned HTTP 404: Artist 'X' not found`), and two widely connected ends are
its 422 or 504 `path search too broad`. The route never answers `null`; if it did, that would be
an unexpected reply, reported as `API returned a JSON null where an object was expected`.
A confirmation for `set_consent` that comes back without the answer the form asks for is refused
as `consent not granted: the collector's answer could not be read`, with nothing sent.

## Media filter and block

Both `search` and `get_release_details` speak the ADR 0007 canonical media taxonomy.
`common.agent_tools.discovery` is supplied by the installed `groovemap-agent-tools` package;
`common.media` is supplied by the installed `groovemap-runtime` package.

- **`search`'s `media` filter** takes any mix of family ids (`vinyl`, `shellac`,
  `grooved_other`, `tape`, `optical`, `digital`, `video`, `other`) and narrower medium ids
  underneath them (for example `vinyl_12`, `optical_cd`, `tape_cassette`). A family id matches
  every medium in that family; a medium id matches only itself. Ids are validated against the
  taxonomy before the request reaches the Catalog API, which reads the filter as repeated
  `media` query parameters on `GET /api/search`.
- **`search`'s `country` filter** narrows release results only: artist and label hits are not
  filtered. Releases with no recorded country are still included, since catalog-api's clause is
  `country IS NULL OR country = ANY(...)`. Values are sent as repeated `country` query
  parameters on `GET /api/search` and omitted when not given. The Catalog API matches each
  value exactly as the catalog stores it (Discogs writes country names such as `Japan`, not ISO
  codes; no case or code folding) and strips blank values (`catalog-api`
  `api/routers/search.py:122-162`, `api/queries/search_queries.py:185-207`).
- **`get_release_details`'s response** carries an additive top-level `media` block when the
  release has media data:

  | Field | Meaning |
  | --- | --- |
  | `families` | Sorted family ids the release's media belong to. |
  | `items` | One entry per medium: `family`, `medium`, `qty`, and attributes (`size_inches`, `speed_rpm`, `channels`, `codec`, `variants`, `appearance`). |
  | `release_kind` | `album`, `single`, `ep`, `broadcast`, `other`, or `null`. |
  | `edition` | Edition facts such as `reissue`, `remastered`, `limited`, `promo`. |
  | `unmapped` | Raw provider values the taxonomy did not recognize, kept for coverage rather than dropped. |

  See [ADR 0007](https://github.com/groovemap-music/design/blob/main/docs/adr/0007-canonical-media-taxonomy.md)
  in the `design` repository for the full block shape, including `packaging`, `container`,
  `traits`, and `flags`.

## Company credits block

`get_release_details` also passes through the ADR 0011 top-level `companies` block
unchanged when supplied by the Catalog API. `companies_version` identifies the block
schema; `items` contains company credits with `name`, numeric `discogs_id`, original
`role`, normalized `role_category`, and optional `catno`. `role_categories` lists the
categories present, while `unmapped.roles` retains provider roles outside the taxonomy.
The tool does not infer, rename, or discard company credits.

`Discogs` in an argument description means the upstream catalog identifier namespace. It
is a data-source protocol term, not the name of this server or the GrooveMap project.

Run `just protocol-check` after changing a tool, route, or promoted contract. See
[architecture and ownership](architecture.md) for the promotion boundary.
