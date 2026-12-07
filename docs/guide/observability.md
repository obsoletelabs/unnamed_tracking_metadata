# Logs, metrics and service objectives

## Enable telemetry

Both features are opt-in and require a restart:

```dotenv
ATLAS_JSON_LOGS=true
ATLAS_METRICS_ENABLED=true
```

## Liveness and readiness

The two probes answer different questions; point each orchestrator check at the right one.

| Endpoint | Question | Touches | Result |
| --- | --- | --- | --- |
| `GET /api/v2/health` | Is the process serving at all? Restart it if not. | nothing external | always `200 {"status":"ok"}` plus `media: ok\|unwritable` |
| `GET /api/v2/ready` | Should this instance receive traffic now? Hold traffic if not. | database, migration table, media directory | `200 {"status":"ready"}`, `200 {"status":"degraded"}` or `503 {"status":"not_ready"}` |

`/ready` returns **503 `not_ready`** when the database does not answer a trivial query, or when migrations are pending
(for example during a rolling upgrade with `ATLAS_AUTO_MIGRATE=false`). It returns **200 `degraded`** when
the database and schema are fine but the artwork directory (`ATLAS_MEDIA_DIR`) is not writable: the instance
still serves catalogue reads and writes, so it stays in rotation, but artwork cannot be cached and an
operator should look (`atlas_ready_check{check="media"}` is 0). If the migration state cannot be determined
(`unknown`) the instance stays ready, exactly as before, and `atlas_schema_state{state="unknown"}` shows it.
Neither probe depends on external providers, responses carry `Cache-Control: no-store`, and the public bodies
stay minimal on purpose (no paths, versions or error text). An administrator token gets the detail from
`GET /api/v2/status`: `checks.database` (`ok\|unavailable`), `checks.schema` (`current`, `behind`
or `unknown`), `checks.media`, `checks.readiness` and `checks.provider_failures`. Use the liveness probe
for restarts only: wiring `/ready` to a restart policy would restart healthy pods during a slow migration.

With metrics enabled, `GET /metrics` accepts a dedicated token with the **metrics** scope
or an administrator API token. A read, sync or personal token cannot scrape it. When disabled,
the endpoint returns 404. Create a credential with `atlas token --name prometheus --scopes metrics`
and store its output in your secret manager. Do not put it in a scrape URL or repository.

Example Prometheus job (the file contains only the token, readable by Prometheus):

```yaml
scrape_configs:
  - job_name: atlas
    scheme: https
    static_configs:
      - targets: [atlas.example.org]
    authorization:
      type: Bearer
      credentials_file: /run/secrets/atlas-metrics-token
```

## Exported measurements

| Metric | Meaning |
| --- | --- |
| `atlas_uptime_seconds` | Current process uptime |
| `atlas_http_requests_total` | Requests by bounded method, route template and status. Status `499` is a client that left before any response was started; it is never counted as a 500 |
| `atlas_http_request_duration_seconds` | Request duration histogram, sum and count, in seconds. Buckets (`le`): 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, +Inf |
| `atlas_http_requests_in_flight` | Requests running now, including the scrape that reads it (an idle server reads 1). Released in a `finally`, so a cancelled or failed request is not leaked |
| `atlas_http_request_errors_total` | Requests that did not succeed, by `class`: `client_error` (4xx), `server_error` (a 5xx a handler returned), `unhandled_exception` (an exception escaped; the client sees a generic 500) or `client_disconnect`. One class per request, never more: a disconnect takes precedence over a status or exception the same request also produced. All four are always exported |
| `atlas_ready` | One when `/api/v2/ready` would answer 200 (`ready` or `degraded`), zero when it would answer 503 |
| `atlas_ready_check` | One series per dependency, `check` is `database`, `schema` or `media`; zero is the failing one. `media` at zero is `degraded`, not an outage |
| `atlas_schema_state` | One-hot over `state` = `current`, `behind`, `unknown` |
| `atlas_collector_success` | One per scrape collector (`collector` is `readiness`, `feed`, `upgrade`, `outbox`, `peers`, `sync_upstreams`, `providers`, `backup`, `database`, `catalog` or `media_storage`, plus `group` on a node in an owner group); zero means that collector failed and its series are absent from this scrape (unavailable, not zero) |
| `atlas_collector_duration_seconds` | How long that collector took in this scrape (a gauge, not a histogram) |
| `atlas_feed_head` | This node's own signed feed head |
| `atlas_upgrade_complete` | One when the C16 upgrade journal is done (or there is none: a fresh database), zero while a stage is still pending |
| `atlas_upgrade_stage` | One-hot over `stage` (`replay`, `rescan`, `introduce_missing`, `introduce_all`, `relations`): one on the stage this node is currently working through, zero on every other name |
| `atlas_upgrade_stage_left` | Introduce-batch entries left to process in the current stage (0 once it is done, or outside an introduce stage) |
| `atlas_upgrade_skipped_scope_ceiling` | Relations the upgrade journal skipped signing because they named a C14 scope-ceiling'd record |
| `atlas_sync_cursor` | Applied position per independently trusted origin |
| `atlas_sync_head` | Highest transport-reported head observed for an origin |
| `atlas_peer_lag_entries` | Entries between that origin's observed head and applied cursor, labeled per peer |
| `atlas_sync_upstream_head` | Named heads per origin: `head` is `observed`, `downloaded`, `verified` or `applied` |
| `atlas_sync_parked_entries` | Entries held back behind a parked one (they need a newer release) per origin |
| `atlas_sync_quarantined_entries` | Known entries that failed to apply and are retried, per origin |
| `atlas_sync_refused` | One when this node refused the origin's protocol |
| `atlas_sync_rewound` | One when the origin advertised fewer signed entries than this node verified, or changed one (rewind or fork); never reported in sync while set |
| `atlas_sync_backlog_full` | One when parked backlog reached `ATLAS_SYNC_MAX_PARKED_BACKLOG` and downloading paused |
| `atlas_sync_in_sync` | One only when every head the origin reported is verified and applied, with nothing parked, quarantined or refused |
| `atlas_peer_last_success_timestamp_seconds` | Last successful pull per enabled peer; zero before first success |
| `atlas_peer_error` | One when the last peer pull failed |
| `atlas_sync_waiting_entries` | Entries waiting for a game this node does not hold yet, per origin (not failures; applied when the game arrives) |
| `atlas_sync_waiting_records` | Games those waiting entries wait for, per origin |
| `atlas_sync_open_failures` | Open entries per origin that are not applied: waiting plus quarantined |
| `atlas_sync_woken_total` | Arrivals of a game that applied waiting entries, per origin and `trigger` (`record`, `obs`, `bridge` for an `atlas-record` observation, `detach`, `group` for an answer from the owner group) |
| `atlas_peer_status` | One for the peer's current status (`status` is `paused`, `not_contacted`, `needs_you`, `unreachable`, `empty`, `catching_up`, `caught_up_waiting` or `caught_up`), zero for the others, per peer |
| `atlas_feed_records` | Authority only: live games by `state`: `introduced` to followers, `not_federated` (never introduced), `missing` (named by a signed entry but never introduced: `atlas feed introduce --missing` would publish them) |
| `atlas_outbox_messages` | Pending, failed and sent email counts; failed deliveries may be retried |
| `atlas_provider_failures_total` | Provider fetch failures in this process |
| `atlas_backup_enabled` | Whether scheduled archive storage is configured |
| `atlas_backup_last_success_timestamp_seconds` | Newest archive timestamp in the configured directory; zero if absent |

### More measurements (#69-#76)

Every family below is recorded by the process that did the work (except where it says *collector*: those are read at
scrape time). Types, units and label values are fixed in `atlas/instruments.py`; each family also carries a `# HELP`
line. Counters reset when the process restarts (unless `ATLAS_METRICS_DIR` is set, see below); `rate()` and
`increase()` handle that.

**Service and scrape (#69)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_http_response_bytes_total` | counter (bytes) | `route` (same budget as requests), `kind` = `html json image text other` | Response body bytes the application sent, measured at the ASGI layer (before any proxy compression). A client that leaves early counts what was sent |
| `atlas_collector_refresh_duration_seconds` | histogram (s) | `collector`, `outcome` = `ok error` | Time each collector took; for the cached collectors only when they actually refresh. Buckets 0.05 … 900 |
| `atlas_collector_cache_age_seconds` | gauge (s, collector) | `collector` = `catalog media_storage` | Age of the cached result this scrape served |
| `atlas_metrics_workers` | gauge (collector) | none | Only with `ATLAS_METRICS_DIR`: worker snapshots with a heartbeat in the last 120 s |

Client disconnects are `atlas_http_request_errors_total{class="client_disconnect"}` (and status `499`), never a 500.

Why there is no `atlas_http_disconnects_total`: the issue proposed one, but a disconnect is already one of the
mutually exclusive classes of `atlas_http_request_errors_total`. A second counter for the same event would
double-count it in any `sum` over the error classes, so the class is the disconnect series. A response the client
abandoned part-way keeps the status it was already sent (usually 200) and its sent bytes; the request is still one
`client_disconnect`. Status `499` appears only when the client left before any response was started.

Unavailable is not zero. When the `readiness` collector cannot run (`atlas_collector_success{collector="readiness"}`
is 0), `atlas_ready`, `atlas_ready_check` and `atlas_schema_state` are **absent** from that scrape; only a measured
failing check is `0`. Alert on `atlas_ready == 0` for "not ready" and on `atlas_collector_success == 0` for "could not
tell". A cached collector (`catalog`, `media_storage`) that fails to refresh is not cached: the next scrape tries
again, so a persistently failing refresh costs one attempt per scrape (visible as
`atlas_collector_refresh_duration_seconds{outcome="error"}`), and a scrape that arrives while another refreshes is
served the previous result (or, with none yet, that collector is reported unavailable).

**Providers (#71)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_provider_calls_total` | counter | `provider`, `operation` = `search fetch achievements achievement_stats`, `outcome` = `ok empty cache_hit negative_cache_hit stale_served error timeout cancelled unavailable` | One per **logical** lookup, however it was answered. `error` and `timeout` are failures of the upstream (`timeout`: the failing attempt timed out; it was counted as `error` in the first release of this series). `cancelled`: the call was stopped (task cancellation or interrupt) before it finished; it says nothing about the provider and is not a strike against its circuit. `unavailable`: held back (circuit open or budget exhausted) with nothing cached |
| `atlas_provider_call_duration_seconds` | histogram (s) | `provider`, `outcome` = `ok empty error timeout cancelled` | Wall time of a logical lookup **that went upstream**, covering every attempt it made (IGDB: the token request and the query). Cache answers and held-back calls make no observation, so the quantiles are upstream latency, not a blend with 0 s cache hits. Buckets 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 60 |
| `atlas_provider_cache_requests_total` | counter | `provider`, `result` = `hit negative_hit miss stale` | The provider cache (`ATLAS_PROVIDER_TTL_SECONDS`, `…_NEGATIVE_TTL_SECONDS`). `stale`: an expired row served because the provider failed or was held back. Atlas sends no conditional requests (no `If-None-Match` or `If-Modified-Since`), so there is no 304 or revalidation outcome |
| `atlas_provider_requests_total` | counter | `provider`, `outcome` = `ok http_429 http_4xx http_5xx timeout transport invalid_payload cancelled error` | Upstream HTTP **attempts**, including IGDB's token request; one lookup can make several. `cancelled`: the attempt was stopped; `error`: any other failure that is not an HTTP result (never counted as `ok`) |
| `atlas_provider_request_duration_seconds` | histogram (s) | `provider`, `outcome` | Latency of one attempt, timeouts included. Buckets as for HTTP requests |
| `atlas_provider_backoff_total` | counter | `provider`, `reason` = `circuit_open budget_exhausted circuit_tripped` | Calls this process held back, and the failures that opened the circuit (5 in a row open it for 60 s) |
| `atlas_provider_rate_limit_remaining` | gauge | `provider` | The value of the last response that carried `X-RateLimit-Remaining` or `RateLimit-Remaining` (a whole number). Absent means unknown, not zero, and so does any other header form |
| `atlas_provider_rate_limit_reset_timestamp_seconds` | gauge (Unix s) | `provider` | Absolute Unix time at which the provider said the window resets. Read from `X-RateLimit-Reset` (a value above 10^9 is taken as a Unix time, a smaller one as seconds from now), `RateLimit-Reset` (same rule) or, when neither is present, `Retry-After` in seconds (the HTTP-date form is not read). Absent when never reported |

Atlas does **not retry** provider calls: a failure is answered from the stale cache when there is one, otherwise it
fails, and repeated failures open the circuit. That is why there is no `atlas_provider_retries_total`;
`atlas_provider_backoff_total` records the backoff decisions instead, and a new retry loop would need its own counter
with a bounded reason. `provider` values are the configured provider names (at most 16; any further one is folded into
`other`). `atlas_provider_failures_total` is kept for compatibility and still counts every failed upstream lookup,
timeouts included.

*Logical lookup versus attempt.* A lookup is what a caller asked for; an attempt is one HTTP request made to answer it.
Use `atlas_provider_calls_total` for "did the caller get an answer" and `atlas_provider_requests_total` for "what did
the provider return". They differ when the cache answers (no attempt), when a provider needs a token first (two
attempts) and when a call is held back (no attempt).

*Quota gauges.* Atlas only reads these headers; it never computes a quota and gives providers no default. The
adapters do not require them, and this guide does not claim which upstream sends them: that was not checked against
the live providers. The gauges are set from the last response that carried the header, so they are "as of the last
call", not live: after the reset time has passed the number is out of date until the next request. Alert on them
together with the reset time (see `AtlasProviderQuotaLow`). With several workers the gauge takes the lowest remaining
and the latest reset of the workers that are alive. A provider that sends nothing has no series.

**Federation (#70)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_federation_batches_total` | counter | `follow` = `own relayed`, `outcome` = `ok empty timeout transport_error http_error untrusted refused rewound fork verification_failed backlog_full error` | One per page pulled from a peer. `refused`: protocol negotiation failed; `untrusted`: unpinned or mismatching key |
| `atlas_federation_batch_duration_seconds` | histogram (s) | `stage` = `fetch verify apply` | `fetch`: the info and changes requests; `verify`: signatures, sequence and retention; `apply`: in-order apply and due retries. `verify`/`apply` only for pages that committed |
| `atlas_federation_entries_total` | counter | `result` = `received retained duplicate applied noop parked quarantined waiting` | Entries in committed pages: received, retained (new to this node), duplicate (already retained, identical: replay), and what applying them did |
| `atlas_federation_received_bytes_total` | counter (bytes) | `request` = `info changes` | Response bytes of this node's sync requests |
| `atlas_federation_verification_failures_total` | counter | `reason` = `signature untrusted_key key_mismatch rotation sequence kind fork rewind protocol` | Pages refused before anything was applied |

These counters carry **no peer or origin label**: per-peer state stays in the existing `atlas_peer_*` and
`atlas_sync_*` gauges (one series set per configured peer or pinned origin). Outgoing feed bytes are
`atlas_http_response_bytes_total{route="/api/v2/sync/changes"}` on the serving node. Pending work is the existing
`atlas_sync_parked_entries`, `atlas_sync_quarantined_entries` and `atlas_sync_waiting_entries`. Nothing here changes a
trust decision; observed heads remain unsigned hints, and `ok` pulls with zero lag still do not prove an unreachable
authority has nothing newer.

*What was proposed in #70 and where it is.* The issue's six proposals map as follows. `atlas_federation_transfer_bytes_total`
shipped as `atlas_federation_received_bytes_total`, because only the incoming direction is measured by the pulling
node (the name says so; it is not a total of both directions). The outgoing direction is the serving node's
`atlas_http_response_bytes_total{route="/api/v2/sync/changes"}`: there is no second counter for it. There is **no**
`atlas_federation_pending_entries`: the sync engine retains deferred work only as `sync_failure` rows, which the
`atlas_sync_*` gauges already export per origin (a second gauge would repeat them). Use
`atlas_sync_parked_entries` (needs a newer release), `atlas_sync_quarantined_entries` (failed, retried),
`atlas_sync_waiting_entries` (waiting for a game this node does not hold yet) and `atlas_sync_open_failures`
(waiting plus quarantined, against the bound that pauses applying).

*Semantics.*

* One `atlas_federation_batches_total` increment per call of a pull (a page), whatever way it ends, including a cancelled
  one (`error`). A failed pull and its retry are two increments. `empty` is a page with nothing new, not a failure.
* `outcome` classes: `untrusted` and `verification_failed` both come with a `reason` on
  `atlas_federation_verification_failures_total`; `refused` is counted there as `protocol`; `rewound` as `rewind`;
  `fork` as `fork`. `timeout`, `transport_error`, `http_error` and `error` are not verification failures: they say nothing
  about the peer's signed history, and nothing was verified or applied.
* `atlas_federation_entries_total` is recorded **only for a page that committed**. A page refused halfway (a bad
  signature on entry 7) rolled back, so it adds nothing there and shows only as its batch outcome and reason.
  `received = retained + duplicate`; `duplicate` is an identical entry the node already held (two pulls racing for the
  same page), it is not applied twice and it is not a fork (a changed retained entry is `fork`). `applied`, `noop`,
  `parked`, `quarantined` and `waiting` count what applying did, per entry, in feed order; entries behind a parked one are
  not tried and so are in none of them until the backlog is released.
* `atlas_federation_batch_duration_seconds` has buckets 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 900 s. `fetch` is
  observed when a pull got past negotiation (including one that then found the backlog full and made no changes request);
  a pull refused, failed in transport or answered with an error status before that has no observation. `verify` and `apply`
  are observed only for pages that committed.
* **Unavailable is absent.** A node that federates with nobody exports no `atlas_federation_*` series and no per-origin
  `atlas_sync_*` series, not zeros. Disabled metrics (`ATLAS_METRICS_ENABLED` off) record nothing and change nothing a pull does.
* **Reset and aggregation.** The five families are process counters: they restart at zero with the worker and `rate()` /
  `increase()` handle it. With `ATLAS_METRICS_DIR` the workers on a host are summed; across replicas use `sum by (...)`.
  Sums are meaningful because every pull is made by exactly one process; `atlas_sync_*` and `atlas_peer_*` gauges come from the
  database, so across replicas use `max by (node_id)`, not `sum`. A restart loses no authority state (cursor, retained
  entries, verified head and trust are in the database): the first pull afterwards is `empty`, not re-applied.
* **Labels.** `follow`, `outcome`, `stage`, `result`, `request` and `reason` are fixed enums (above); a failed pull never
  puts an exception text, URL, token or origin id into one. The five families have at most 24 + 3 + 8 + 2 + 9 series
  per process. The per-origin gauges carry `node_id` for origins this node pins (`ATLAS_TRUSTED_KEYS` or a configured
  peer) or already holds verified entries or a cursor for; an origin answering with a key nobody pinned is `untrusted`,
  gets no cursor, no head and no series (`tests/test_metrics_federation.py`). There is no numeric cap on the number of
  pinned origins in code: the bound is the length of that configured list, so keep it small.
* **Unsigned hints stay separate.** `atlas_sync_upstream_head{head="observed"}` is what the origin or relay *claimed*, from
  an unsigned field; `verified` and `applied` are what this node checked and ran. `atlas_peer_lag_entries` compares the
  claim with the cursor. A relay that stays silent about newer entries, or an origin that is offline, shows lag 0 and
  `ok`/`empty` pulls from what it still serves: zero lag is not evidence that nothing newer exists elsewhere. Do not alert
  on "caught up" alone, and do not read these counters as a freshness or recovery guarantee.

**Catalogue quality (#72)** — *collector `catalog`, cached for `ATLAS_METRICS_CACHE_SECONDS` (default 300 s)*

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_catalog_entities` | gauge | `media_type` = built-in types (`game anime movie …`) or `custom`, `state` = `live merged` | Records. `merged` records redirect to a live one and are in no other series |
| `atlas_catalog_field_coverage` | gauge | `media_type`, `field` = `description release_date artwork external_ids developer publisher achievements authors`, `state` = `present missing` | Live records with and without the field. `present + missing` = `atlas_catalog_entities{state="live"}` of that type. A field is exported only for the types it applies to: `achievements` for games, `authors` (a book's credits) for books. `developer` and `publisher` are the credits of the other types. An empty text counts as missing |
| `atlas_catalog_relationships` | gauge | `type` = the C6 relation types or `other`, `state` = `active ended unresolved` | Relations, mutually exclusive. `unresolved` is an active relation with a merged-away or missing endpoint: a defect (an active relation always joins two live records), normally 0 |
| `atlas_catalog_achievement_definitions` | gauge | `state` = `active unobtainable unknown retired` | Catalogue achievement definitions (never unlocks or progress). `unknown`: the source gave no status; `retired`: the source stopped listing it |
| `atlas_catalog_achievement_coverage` | gauge | `field` = `description icon rarity`, `state` = `present missing` | Definitions a source still lists (not `retired`) with and without each field. `icon` is an icon address, `rarity` a measured global percentage. Absent when there are no such definitions |
| `atlas_catalog_review_pending` | gauge | `queue` = `match_review proposal field_conflict` | Open match reviews, pending proposals and fields with conflicting sources |
| `atlas_enrichment_operations_total` | counter | `operation` = `provider_import follower_enrich`, `outcome` (below) | Enrichment work, by operation |
| `atlas_enrichment_queue_jobs` | gauge (collector, cached) | none | Jobs waiting in the follower enrichment queue. Absent while `ATLAS_SYNC_ENRICH_FROM_OWN_PROVIDERS` is off (no queue), so absent is not zero |
| `atlas_book_isbn_rejected_total` | counter | `field` = `isbn_13 isbn_10` | Book edition ISBNs dropped as invalid (bad check digit or length); never guessed |

`atlas_enrichment_operations_total` outcomes by operation:

* `provider_import`: one import of a provider record into the catalogue (an operator's *Import*, the API route, or a
  follower job). `created` (a new record), `matched` (merged into an existing record), `review` (an uncertain match: it
  waits for a curator and no media is attached), `unchanged` (the provider sent the payload this node already holds, or
  an older one: no observation was written; artwork and achievements may still have been refreshed), `not_found` (the
  provider has no such record) and `failed` (the provider was unreachable or anything else raised; the error still reaches
  the caller). Importing a record again after a provider-side change is `matched`, not `created`.
* `follower_enrich`: the C13 §5.1 queue (off by default). `queued` (a job was added when a `record` from a peer
  applied) and `skipped` (a store id was not queued: another record holds it, it is not a valid id, or this node does not
  run that provider) are counted as ids are handled. `completed`, `failed`, `deferred` (over the per-peer hourly
  allowance) and `dropped` (the record is gone or the id was taken meanwhile) are counted once per pass over a job. A
  `failed` or `deferred` job stays queued and is counted again on the next pass, so these count passes, not distinct jobs.
  A `completed` pass also records one `provider_import` outcome.

Semantics, and what is deliberately not exported:

* **Denominators and not-applicable.** Coverage divides by live records of the same media type group, so the ratio is
  `present / (present + missing)`. A field that does not apply to a type is not exported for it, so absence never reads as
  a defect. `atlas_catalog_entities` and the coverage series of a media type exist only once the catalogue holds a record
  of it: an empty catalogue has no coverage series (and no `0/0`), while `atlas_catalog_review_pending` and
  `atlas_catalog_achievement_definitions` are counts over tables that exist and so read a true 0.
* **Not exported, because Atlas does not hold the data.** There is no `invalid` coverage state: values are validated when
  written, so a stored value is present or absent. There is no `queued` or `unchanged`-per-field enrichment: Atlas has no
  enrichment queue other than the follower one above. There is no per-field provenance aggregate: the winning source of
  each field lives in each record's `explain` document and would need a per-record scan, so it is not exported (the
  `field_conflict` queue is). Multiplayer and other custom fields are admin-defined names and are not exported at all (that
  would be a label from user input); no count of individual achievements per player, unlocks or progress exists here.
* **Cost.** The collector is 15 grouped read-only statements, never one per record, and runs at most once per
  `ATLAS_METRICS_CACHE_SECONDS` per process (`tests/test_metrics_catalog_quality.py` asserts the statement count does not
  change with the catalogue). Measured on a synthetic SQLite catalogue (one 4-core sandbox, rows inserted in bulk, so an
  order of magnitude, not a Postgres figure): about 20 ms for 2 000 records, 0.36 s for 50 000 and 2 s for 200 000.
  The time is linear in records. The scrape that triggers a refresh pays it; read
  `atlas_collector_refresh_duration_seconds{collector="catalog"}` on your own data. If it grows past a few seconds raise
  `ATLAS_METRICS_CACHE_SECONDS`.
* **Failure.** The collector is all or nothing: one failing statement drops every `atlas_catalog_*` and
  `atlas_enrichment_queue_jobs` series (never a partial or zero result) and sets `atlas_collector_success{collector="catalog"}`
  to 0. The next scrape retries; the other collectors and the counters are unaffected.
* **Reset and aggregation.** `atlas_catalog_*` and `atlas_enrichment_queue_jobs` are read from the database, so every
  replica reports the same numbers: use `max by (...)`, never `sum`. They are up to `ATLAS_METRICS_CACHE_SECONDS` old.
  `atlas_enrichment_operations_total` is a process counter (restarts at zero, `rate()` and `increase()` cope; with
  `ATLAS_METRICS_DIR` the workers are summed; across replicas use `sum by`). A queue job is a database row, so a restart
  loses no job, only the counters.
* **Labels.** `media_type` is the built-in list plus `custom` (admin-defined type names never become label values), and the
  rest are the enums above. The collector exports at most 16 entity series (8 groups x 2 states), 100 coverage series (8
  groups x 6 fields, plus `achievements` for games and `authors` for books, x 2 states) and 3 x (relation types + 1)
  relationship series, about 175 in all, well under the 2 500-series family budget; `tests/test_metrics_catalog_quality.py`
  checks the count against the data with 30 custom types. No title, id, source name, provider id or person is a label value.

**Media and image cache (#73)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_media_operations_total` | counter | `kind` = `artwork achievement_icon site_logo`, `operation` = `fetch store transform delete`, `outcome` = `ok deferred storage_error error cancelled` or a C12 `media_error` code | `fetch` downloads (from the delivering peer first, then the origin, then the group) and decode-validates; `store` writes a file to `ATLAS_MEDIA_DIR` (downloads and uploads); `transform` re-encodes an upload without metadata; `delete` removes a file. `deferred` is this node's own per-host limit, not a failure; `cancelled` is an interrupt, not an image problem |
| `atlas_media_operation_duration_seconds` | histogram (s) | `kind`, `operation` = `fetch store transform` | Latency of each (a delete is not timed). Buckets (seconds): 0.05 0.1 0.25 0.5 1 2.5 5 10 30 60 300 900 |
| `atlas_media_transfer_bytes_total` | counter (bytes) | `source` = `origin peer group` | Image bytes **received**, counted after content decoding (never wire bytes), whether or not the image then passed validation, and including what was read of a download that was stopped at the size cap. `group`: from a member of this node's owner group, `assist.blob` |
| `atlas_group_assist_jobs_total` | counter | `result` = `applied none_has_it merge_hint rejected error media_type_not_adopted` | Records this node asked its owner group for, by result (see [node groups](node-groups.md#asking-your-nodes)) |
| `atlas_group_assist_rejected_total` | counter | `reason` = `bad_signature wrong_requester hash_mismatch bad_image too_large` | Group answers refused before anything applied; the helper is suspect for an hour |
| `atlas_group_assist_bytes_total` | counter (bytes) | `role` = `served asked` | Image bytes moved by the group media fallback |
| `atlas_group_assist_lookups_total` | counter | `role` = `asked answered`, `outcome` = `ok not_found throttled refused error` | Provider lookups made through the group, or for a member |
| `atlas_link_requests_total` | counter | `endpoint` = `challenge device approve token link contributions status withdraw rotation unlink revoke`, `result` = `ok invalid invalid_request invalid_scope invalid_client invalid_grant invalid_dpop_proof authorization_pending slow_down access_denied expired_token unsupported_grant_type unauthorized refused rate_limited frozen off retry` | Node link requests on a main Atlas (see [linking to a main Atlas](linking-to-a-main-atlas.md)). `retry`: a node repeated a key rotation whose answer it never received, and got fresh tokens for its new key |
| `atlas_link_contributions_sent_total` | counter | `result` = `accepted duplicate refused retry unauthorized error` | Contributions a linked node sent to its main Atlas, by the main's answer |
| `atlas_media_cache_requests_total` | counter | `route` = `image media`, `result` = `hit redirect miss refused` | `image`: `/api/v2/artwork/{id}/image`; `media`: `/media/{digest}` on the API and the site. `refused`: the source's policy does not serve it here |
| `atlas_media_cache_evictions_total` | counter | `reason` = `manual` | Images forgotten by *Clear cache*; Atlas has no automatic expiry or size-based eviction |
| `atlas_media_storage_present` | gauge (collector) | none | 1 when `ATLAS_MEDIA_DIR` exists; when 0 the usage series below (and `atlas_media_filesystem_bytes`) are absent (unknown, not zero) |
| `atlas_media_storage_bytes`, `atlas_media_storage_files` | gauge (collector, cached) | none | Bytes and files under `ATLAS_MEDIA_DIR` as **this instance** sees it: per node, or the shared total when replicas mount one volume (then use `max`, not `sum`) |
| `atlas_media_storage_scan_truncated` | gauge (collector) | none | 1 when the walk stopped at 200 000 files (the byte count is then a lower bound) |
| `atlas_media_filesystem_bytes` | gauge (collector, cached) | `state` = `free total` | Free and total bytes of the filesystem under `ATLAS_MEDIA_DIR` as the operating system reports them to this process (a container sees its volume; an overlay or a shared volume can include other data). Absent when the system cannot say. This is the only capacity Atlas can know: there is no configured budget |
| `atlas_media_artwork` | gauge (collector, cached) | `state` = `total cached failing` | Artwork rows. Read from the database, so exported whether or not the directory exists |

Served image bytes are `atlas_http_response_bytes_total{kind="image"}`. Atlas answers image requests with the full file
(no 304 handling of its own), so a CDN or proxy cache in front is where conditional revalidation shows up. There is no
storage budget setting, so no budget series is exported.

What each proposal in the issue maps to, and what is not exported because Atlas does not do it:

* **Revalidate, conditional fetches, 304.** Atlas never revalidates a cached image: a downloaded file is content-addressed
  and kept until an administrator clears the cache, and the download sends no `If-None-Match`, `If-Modified-Since` or
  `Range` (`tests/test_metrics_media.py` asserts the request headers). There is therefore no `revalidate` operation, no
  `stale` or `negative-cache` cache result and no 304 byte accounting. An origin that answers 304 anyway is a `status_4xx`
  fetch with no bytes. The nearest thing to a negative cache is the back-off after a failed download (`fail_count`,
  `next_try_at`): the rows waiting on it are `atlas_media_artwork{state="failing"}`.
* **Serve.** `atlas_media_cache_requests_total` is the serve counter (`hit`, `redirect` to the provider host, `miss`,
  `refused`), by route; it counts requests, not bytes. Latency and bytes of a served image are the HTTP families for the
  route templates `/media/{digest}` and `/api/v2/artwork/{art_id}/image`. Bytes are counted from the response body messages
  the server sends: a server that streams the file with the ASGI `pathsend` extension would not show them (uvicorn, the
  container default, does not offer it; this was checked in its source, not by running another server). Atlas adds no
  compression to images, so these are file bytes.
* **Transform.** The only transformation is re-encoding an upload without its metadata (`operation="transform"`, kinds
  `artwork`, `achievement_icon`, `site_logo`); there are no thumbnails or resizes, so none is measured. An upload over the
  size limit is refused before any work and appears only as a 400 in `atlas_http_requests_total`.
* **Delete.** A `delete` is one file removed (by *Clear cache* or by a refused upload being rolled back).
  `atlas_media_cache_evictions_total{reason="manual"}` counts the *images forgotten* by *Clear cache*; two images with the
  same bytes are one file. Atlas has no expiry or size-pressure eviction, so there is no `expired` or `pressure` reason.
* **Stampedes.** The request path never downloads: a request for an uncached image is a `miss`, and the background cache
  does the download, at most `ATLAS_MEDIA_HOST_CONCURRENCY` (default 2) at once and `ATLAS_MEDIA_HOST_RPM` per minute for
  one host per process. A burst of downloads of one URL is therefore visible as `fetch` outcomes (`ok`, or `deferred` when
  the limit held it back), not as many parallel requests to the origin.
* **Disk-write failure.** `store` with `storage_error` (the directory is missing, read-only, full or not a directory). A
  cache pass stops at the first one and the worker retries on its next wake-up (5 s), so a broken volume shows as a steady
  `storage_error` rate and `atlas_background_operations_total{operation="media_cache",outcome="error"}`; the image row is
  left as it was (no back-off, not counted as the image's failure). An upload to a node that cannot store answers 503.
* **Reset and aggregation.** All the counters and the histogram are process counters: they restart at zero with the worker
  and `rate()` / `increase()` cope; with `ATLAS_METRICS_DIR` the workers on a host are summed; across replicas use
  `sum by (...)`. The cache loop runs in every replica, each with its own per-host limits, so a shared volume is written
  by all of them. `atlas_media_storage_*` and `atlas_media_filesystem_bytes` describe the directory as **this instance**
  sees it: per node when each has its own, the shared total when replicas mount one volume (use `max`, never `sum`).
  `atlas_media_artwork` comes from the database (`max`). Cached gauges are up to `ATLAS_METRICS_CACHE_SECONDS` old and the
  directory walk stops at 200 000 files (`atlas_media_storage_scan_truncated`).
* **Labels.** `kind` (3), `operation` (4), `outcome` (the enum above, 23), `source` (3), `route` (2), `result` (4),
  `reason` (1) and `state` are fixed in code: at most 480 `atlas_media_operations_total` series and 240 histogram series,
  counting the `other` value each label folds unexpected input into (the family budget is 2 500).
  No URL, host, digest, file path, entity id or error text is ever a label value, and a failed download never puts the
  origin's message into one (`tests/test_metrics_media.py` runs the failure classes and checks the labels).

**Database and search (#74)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_database_query_duration_seconds` | histogram (s) | `operation` = `select insert update delete other`, `outcome` = `ok error` | Statement execution time from the first SQL keyword only (never SQL text or values). Buckets 0.0005 … 5 |
| `atlas_database_connection_wait_seconds` | histogram (s) | `outcome` = `ok timeout error` | Time to acquire a connection from this process's queue pool: waiting for a free slot, the pre-ping and, for a new connection, connecting. `timeout`: the pool's own timeout (30 s by default) ran out. Buckets 0.0005 … 30. **Absent** for a pool without a queue (see below) |
| `atlas_database_transactions_total` | counter | `outcome` = `commit rollback contention` | Transactions ended (savepoints are not counted). `contention`: rolled back after a `lock_timeout`, `deadlock` or `serialization` error (it is then not also counted as `rollback`). A contention error inside a savepoint that the caller recovers from, and then commits, is `commit` |
| `atlas_database_errors_total` | counter | `class` = `lock_timeout deadlock serialization connection integrity other` | Statement errors. SQLite's `database is locked` is `lock_timeout`; PostgreSQL classes come from SQLSTATE (40P01, 40001, 55P03/57014, 08xxx) |
| `atlas_database_pool_connections` | gauge (collector) | `state` = `checked_out idle overflow` | The SQLAlchemy queue pool of **this process**; absent for a pool without such numbers |
| `atlas_database_pool_size` | gauge (collector) | none | Configured pool size |
| `atlas_search_duration_seconds` | histogram (s) | `mode` = `title filter browse`, `outcome` = `ok invalid error` | Catalogue search (`/api/v2/games`, the site search): `title` with a title query, `filter` with release-date filters only, `browse` with neither |
| `atlas_search_results` | histogram (records) | `mode` | Records returned per page; buckets 0, 1, 5, 10, 25, 50, 100 (`le="0"` counts zero-result searches) |

Connection wait, per database:

- **PostgreSQL**: the pool is SQLAlchemy's `QueuePool` (`pool_size` 5, `max_overflow` 10, `pool_timeout` 30 s by default).
  Every `Connection` and `Session` takes its connection through `Engine.raw_connection()`, which is timed. When all
  slots are in use the time is the queueing; otherwise it is the pre-ping round trip (and a connect when the pool
  opens a new connection). A rising p95 with `atlas_database_pool_connections{state="checked_out"}` at the pool size
  is saturation; a rising p95 with idle connections is a slow database or network.
- **SQLite** (a file database): SQLAlchemy uses a `QueuePool` too, so the same series is exported. There is no
  server to connect to, so it is nearly always microseconds, and a value above that is pool queueing. **Waiting for
  SQLite's single writer lock is not connection wait**: that shows up as `atlas_database_errors_total{class="lock_timeout"}`
  and `atlas_database_transactions_total{outcome="contention"}` once `busy_timeout` (5 s) is exceeded, and as the
  `insert`/`update` tail of `atlas_database_query_duration_seconds` before that.
- **An in-memory SQLite database** (`sqlite://`, tests) has one shared connection and no queue: the series is absent.

The series is also absent when metrics are off. Absence means "not measured here", never zero. Because SQLAlchemy has
no event before a checkout, the engine's `raw_connection` is wrapped once per instrumented engine (the pool class and
the dialect are untouched, and no lock is added); an application that gets a connection straight from
`engine.pool.connect()` bypasses it.

There is **no `retry` transaction outcome**: Atlas has no database-level retry loop (a failed transaction surfaces
as an error, and the caller or the client repeats the request), so there is nothing to count, and the issue's
proposal is not met there. There is also no search index lifecycle (search runs on indexed columns of the catalogue
tables, with no full-text or external index to build or rebuild), so **`atlas_index_operations_total` is not
exported**; it would be added with an index feature, not before.

Reset behaviour and aggregation: these are process counters like every family in this guide. They restart at zero
when a worker starts (use `rate()`/`increase()`, which handle resets) and are summed over workers on a host when
`ATLAS_METRICS_DIR` is set; across replicas, sum in Prometheus. Pool occupancy (`atlas_database_pool_*`) is per
process (per scrape of that worker's pool), so on several workers use the per-instance value, not a sum, for
saturation.

Instrumentation cost: the statement hooks add two `perf_counter()` calls and one histogram update (a dictionary
update under a lock, about 1 us measured) per statement, and the pool timer one more pair per connection
acquisition; nothing is added when metrics are disabled. `python -m tools.bench_db_metrics` measures it on a
catalogue workload (title searches, release-date filters, browse pages and record details against a seeded
catalogue): see the pull request that added it for the numbers on a given machine.

**Background work, mail and recovery (#75)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_background_operations_total` | counter | `operation` = `housekeeping price_purge decision_prune retired_purge media_cache mail_delivery mail_purge backup sync_round scheduled_introduce group_round link_round scope_projection upgrade_step`, `outcome` = `ok error skipped` | Runs of each task in this process. `skipped`: `backup` not due yet, `media_cache` with caching off. `scope_projection` runs inside `housekeeping`, so its time is part of that run too. `upgrade_step` (the next batch of the upgrade journal) is its own run at the start of each sync pass, before `scheduled_introduce` and `sync_round` |
| `atlas_background_operation_duration_seconds` | histogram (s) | `operation` | Run time. Buckets 0.05 … 900 |
| `atlas_background_schedule_delay_seconds` | histogram (s) | `loop` = `housekeeping media_cache mail backup sync link` | How much later than planned a loop woke up (thread and CPU contention). The owner-group loop wakes on events and is not measured |
| `atlas_mail_deliveries_total` | counter | `outcome` = `sent failed`, `class` = `none transient permanent auth connection protocol invalid` | SMTP attempts. Retries are separate attempts; `atlas_outbox_messages` stays the durable state |
| `atlas_mail_oldest_pending_timestamp_seconds` | gauge (Unix s, collector) | none | Creation time of the oldest unsent message (including failed ones still retried). **Absent when the queue is empty** |
| `atlas_backup_last_verified_timestamp_seconds` | gauge (Unix s, collector) | none | Last archive verified against its manifest (scheduled backups, `atlas backup drill`); zero if never. Stored in the database, so every worker reports it |
| `atlas_backup_last_restore_drill_timestamp_seconds` | gauge (Unix s, collector) | none | Last passing `atlas backup drill` (an isolated restore with row counts checked); zero if never |

Archive present (`atlas_backup_last_success_timestamp_seconds`), archive verified and restore drill passed are three
different facts and are exported separately. None of them proves the recovery time objective; only a timed full
rehearsal does. Metric tests never send mail or restore into a live database.

**Identity, consent, tokens and authorization (#76)**

| Metric | Type | Labels | Meaning |
| --- | --- | --- | --- |
| `atlas_identity_flows_total` | counter | `flow` = `password oidc_signin oidc_link`, `outcome` = `ok bad_credentials rate_limited provider_cancelled state_invalid state_expired browser_mismatch provider_refused verification_failed link_conflict not_allowed no_account registration_closed account_unavailable` | One terminal outcome per sign-in or link attempt. `provider_cancelled` (the user or provider stopped) is separate from failures. `verification_failed` includes DNS errors and timeouts reaching the provider |
| `atlas_oidc_consent_decisions_total` | counter | `decision` = `allowed denied invalid_request` | Atlas as OpenID provider: the consent screen. `invalid_request`: refused before consent (unknown client, redirect, PKCE or scope) |
| `atlas_oidc_stage_duration_seconds` | histogram (s) | `stage` = `authorize token userinfo callback`, `outcome` = `ok error` | Stage latency |
| `atlas_token_operations_total` | counter | `token` = `authorization_code access_token`, `operation` = `issue exchange validate revoke`, `outcome` = `ok invalid expired reused redirect_mismatch pkce_failed account_unavailable client_disabled client_auth_failed unsupported_grant` | OpenID provider token lifecycle |
| `atlas_client_requests_total` | counter | `client` = `playnite jellyfin emby plex other` | Requests to the client API subset (CONTRACT-C15 §10.2), by the connector named in `User-Agent: atlas-connector-<host>/<version>`; any other agent counts as `other` |
| `atlas_authorization_decisions_total` | counter | `scope` = `read contribute curate sync metrics admin`, `decision` = `allowed denied`, `reason` = `ok missing_token insufficient_scope rate_limited` | API token checks, by the scope the endpoint requires |
| `atlas_auth_rate_limit_decisions_total` | counter | `operation` = `api login register password_reset email_verification mfa oidc_token oidc_callback group import account`, `decision` = `allowed limited` | Every rate-limiter decision, by the operation class its key belongs to (the key, which holds addresses and ids, is never exported) |

There is no "stale consent" outcome: Atlas asks for consent on every authorization and stores none to go stale. No
subject, email, claim, client id or redirect address is ever a label.

### Workers and replicas

Request, provider and every other process-recorded counter above are **per process** unless you set
`ATLAS_METRICS_DIR`.

* **One process per instance** (the container default): scrape each instance on its own address (a Kubernetes
  `PodMonitor`, or one static target per instance). Never scrape through a load balancer that picks a random instance:
  each scrape would see a different process's counters and `rate()` becomes meaningless.
* **Several worker processes behind one address** (for example `uvicorn --workers 4`): set `ATLAS_METRICS_DIR` to a
  private directory the workers share (same host, writable by Atlas only). Each worker writes its counters and histograms
  there every 5 seconds and on every scrape; whichever worker answers `/metrics` sums them all. Counters stay monotonic
  across worker restarts: a worker silent for 120 s is folded into `retired.json` instead of dropped.
  `atlas_http_requests_in_flight` and the provider quota gauges count live workers only (each other worker's value is as of its last snapshot, at most 5 s old; a worker that stopped or was killed contributes nothing, so a restart never leaves a stuck in-flight value). `atlas_metrics_workers` shows
  how many are live. The directory holds only metric names, the bounded label values above and numbers. A worker's
  last 5 seconds of counts can be lost if it is killed without shutting down.

Aggregate across instances with `sum by (...)` over **counters, histograms and `in_flight`**. Do **not** add up the
**database-derived gauges** (`atlas_feed_head`, `atlas_outbox_messages`, `atlas_mail_oldest_pending_*`,
`atlas_sync_*`, `atlas_peer_*`, `atlas_schema_state`, `atlas_catalog_*`, backup timestamps, and
`atlas_media_storage_*` on a shared volume): every instance reads the same data, so use `max by (...)`.
`atlas_ready`, `atlas_ready_check` and `atlas_database_pool_*` are per instance on purpose. A scrape request appears in
request counters on the following scrape.

### Label budget and scrape cost

Every label value comes from a fixed set in code, never from a request:

| Label | Values | Bound |
| --- | --- | --- |
| `method` | `GET POST PUT PATCH DELETE OPTIONS HEAD OTHER` | 8 |
| `route` | the matched route **template** (`/game/{cid}`), `unmatched` for anything that matched no route (including static files and scanners), or `other` | at most 512 distinct, then folded into `other` |
| `status` | the response status (100-599), `499` for a client that left first, `0` for an invalid value | what the application can return |
| `class`, `check`, `state`, `collector`, `head`, `kind`, `operation`, `outcome`, `result`, `reason`, `stage`, `mode`, `follow`, `source`, `request`, `media_type`, `field`, `type`, `queue`, `loop`, `flow`, `decision`, `token`, `scope`, `route` (media) | fixed names listed above | constant; `tests/test_metrics_catalogue.py` computes the worst-case series count of every family |
| `peer_id`, `node_id` | rows an administrator configured and nodes this node pins | one series set per configured peer or origin; keep these lists small |
| `provider` | configured provider names | at most 16 per process, then `other` |

No label ever carries an account, client, email, IP, token, URL, query text, title, error message or plugin
name. Do not add a label called `job`: Prometheus reserves it for the scrape job.

A scrape runs one `SELECT 1`, one small read of the migration table, one temporary-file create-and-delete in the
media directory, a few indexed or grouped reads (feed head, outbox states and oldest pending message, peers, cursors,
the two backup evidence rows) and a directory listing for the backup timestamp. The migration scripts are parsed once
per process. The two expensive collectors are cached per process for `ATLAS_METRICS_CACHE_SECONDS` (default 300):
`catalog` (15 grouped `COUNT` queries) and `media_storage` (a walk of `ATLAS_MEDIA_DIR`, stopped at 200 000
files, plus three artwork counts). While one scrape refreshes a cached collector, a concurrent scrape is served the
previous result rather than starting a second refresh. Scrape every 15 to 60 seconds, not faster, and watch
`atlas_collector_duration_seconds` and `atlas_collector_refresh_duration_seconds`.

Measured cost of the recording itself (SQLite, one Windows development host, so treat the numbers as an order of
magnitude): statement timing adds about 6 to 9 microseconds to each statement (14-16 µs to 21-24 µs for `SELECT 1`);
a title search is still one statement; the `catalog` collector runs 15 grouped queries and took about 20 ms on a
2 000-record catalogue (a different, Linux sandbox; see the catalogue section for 50 000 and 200 000 records). Every other family costs a dictionary update under a lock, and nothing at all while
`ATLAS_METRICS_ENABLED` is off.
Each collector is isolated: if one fails, the rest of the scrape is still returned, the failed collector's
series are **absent** (not zero) and `atlas_collector_success{collector=...}` is 0. If the database itself is
down the token check fails first, the scrape returns an error and Prometheus records `up == 0`; use
`/api/v2/ready` or `atlas_ready` from the last good scrape to see why.

`atlas_backup_last_success_timestamp_seconds` describes files present, **not proof that a restore succeeded**;
see the verified and drill timestamps above. Filesystem names and error messages are not exported. There are no
distributed traces or consensus-lag metrics.

Entry lag is relative to the highest head observed for a pinned origin (shared when several
peer URLs relay the same origin). It is omitted until a valid head is observed. Heads are
unsigned operational hints; they never authorize feed entries or advance cursors. A cached
relay cannot reveal writes it has not seen, and zero lag is not proof that an unreachable
authority has no newer writes. Alert on stale successful pulls as well as entry lag.

## Safe request logs

JSON request events include node ID, request ID, bounded method, route **template**, HTTP status
and duration. A password-reset URL is logged as `/reset/{token}`, never its token or query.
Bodies, cookies, authorization headers, client addresses and user IDs are omitted. Unmatched
paths share one label, preventing arbitrary URL/cardinality growth.

`X-Request-ID` accepts 1–64 ASCII letters, digits, underscores or hyphens; other values are
replaced with a generated ID. Responses include the ID, including handled errors. Treat it
as correlation data, not authenticated identity. Unexpected errors return a generic message.

Atlas and uvicorn error formatters record source and exception **types**, not raw messages,
arguments or traceback text that might contain credentials. The usual uvicorn access logger
is disabled when JSON logging is enabled. This reduces diagnostic detail deliberately.
Reverse-proxy logs and third-party libraries have separate redaction policies.

## Initial objectives and alerts

These are **targets**, not measured guarantees: 99.5% monthly availability, cached-read p95
below 300 ms, less than 1% 5xx over 30 minutes, recovery point within 15 minutes and recovery
within one hour. The default daily backup schedule cannot meet a 15-minute RPO. Set a suitable
database backup/replication policy and rehearse it before claiming that target.

Start with readiness failing for two minutes, stale/failed peer pulls for several sync
intervals, increasing provider failures, growing email backlog and old backup timestamps.
Tune against real traffic. Histograms can drive p95 alerts; filter the route and exclude
`/metrics` itself. No dashboard or alert delivery service is bundled; example panels follow the rules.

Example Prometheus rule group; adjust thresholds to the configured sync interval and backup
schedule. The peer rules include peers that have never completed a pull:

```yaml
groups:
  - name: atlas
    rules:
      - alert: AtlasPeerStale
        expr: time() - atlas_peer_last_success_timestamp_seconds > 600
        for: 5m
      - alert: AtlasPeerBehind
        expr: atlas_peer_lag_entries > 100
        for: 10m
      - alert: AtlasBackupOverdue
        expr: (time() - atlas_backup_last_success_timestamp_seconds > 90000) and on(job, instance) (atlas_backup_enabled == 1)
        for: 15m
      - alert: AtlasNotReady
        expr: atlas_ready == 0
        for: 2m
        annotations:
          summary: "{{ $labels.instance }} fails readiness"
          description: "Look at atlas_ready_check: database, schema (pending migrations) or media."
      - alert: AtlasMediaDegraded
        expr: atlas_ready_check{check="media"} == 0
        for: 10m
      - alert: AtlasCollectorFailing
        expr: atlas_collector_success == 0
        for: 10m
      - alert: AtlasScrapeDown
        expr: up{job="atlas"} == 0
        for: 5m
      - alert: AtlasServerErrors
        expr: sum by(job, instance) (rate(atlas_http_requests_total{status=~"5.."}[30m])) / sum by(job, instance) (rate(atlas_http_requests_total[30m])) > 0.01
        for: 5m
```

## Example queries and dashboard

These queries use only the series above. Replace `job="atlas"` with your scrape job name; the application
never sets a label called `job`. They are examples to tune against real traffic, not an availability or recovery
guarantee: counters show what this process saw, not what clients experienced.

```promql
# Instances that fail readiness, and which dependency
atlas_ready == 0
atlas_ready_check == 0

# Request rate, and the 5xx ratio over 5 minutes, excluding the scrape and the health probes (a failing readiness probe answers 503 on every poll; `atlas_ready` and `AtlasNotReady` cover that state)
sum by (instance) (rate(atlas_http_requests_total{route!~"/metrics|/api/v2/ready|/api/v2/health"}[5m]))
sum(rate(atlas_http_requests_total{status=~"5..",route!~"/metrics|/api/v2/ready|/api/v2/health"}[5m]))
  / sum(rate(atlas_http_requests_total{route!~"/metrics|/api/v2/ready|/api/v2/health"}[5m]))

# p95 latency of one route (always aggregate by le)
histogram_quantile(0.95, sum by (le) (rate(atlas_http_request_duration_seconds_bucket{route="/game/{cid}"}[5m])))

# Concurrency: requests running, minus the one scrape reading each gauge
sum(atlas_http_requests_in_flight) - count(atlas_http_requests_in_flight)

# Exceptions that escaped a handler (the client saw a generic 500), and clients that left early
sum(rate(atlas_http_request_errors_total{class="unhandled_exception"}[5m]))
sum(rate(atlas_http_request_errors_total{class="client_disconnect"}[5m]))

# Scrape overhead, and any collector that is currently failing
sum by (instance) (atlas_collector_duration_seconds)
atlas_collector_success == 0
```

A minimal Grafana dashboard (import it, then pick your Prometheus data source for `DS_PROMETHEUS`). It
shows ready instances, failing readiness checks, request rate by status, p95 latency by route, in-flight requests,
error classes and scrape cost:

```json
{
  "title": "Atlas service overview",
  "schemaVersion": 39,
  "refresh": "30s",
  "time": {
    "from": "now-6h",
    "to": "now"
  },
  "templating": {
    "list": [
      {
        "name": "instance",
        "type": "query",
        "datasource": "${DS_PROMETHEUS}",
        "query": "label_values(atlas_ready, instance)",
        "includeAll": true,
        "multi": true
      }
    ]
  },
  "panels": [
    {
      "id": 1,
      "type": "stat",
      "title": "Ready instances",
      "gridPos": {
        "x": 0,
        "y": 0,
        "w": 6,
        "h": 4
      },
      "targets": [
        {
          "expr": "sum(atlas_ready{instance=~\"$instance\"})",
          "legendFormat": "ready",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 2,
      "type": "table",
      "title": "Failing readiness checks",
      "gridPos": {
        "x": 6,
        "y": 0,
        "w": 6,
        "h": 4
      },
      "targets": [
        {
          "expr": "atlas_ready_check{instance=~\"$instance\"} == 0",
          "instant": true,
          "format": "table",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 3,
      "type": "timeseries",
      "title": "Requests per second by status",
      "gridPos": {
        "x": 0,
        "y": 4,
        "w": 12,
        "h": 8
      },
      "targets": [
        {
          "expr": "sum by (status) (rate(atlas_http_requests_total{instance=~\"$instance\",route!~\"/metrics|/api/v2/ready|/api/v2/health\"}[5m]))",
          "legendFormat": "{{status}}",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 4,
      "type": "timeseries",
      "title": "p95 latency by route (seconds)",
      "gridPos": {
        "x": 12,
        "y": 4,
        "w": 12,
        "h": 8
      },
      "targets": [
        {
          "expr": "histogram_quantile(0.95, sum by (le, route) (rate(atlas_http_request_duration_seconds_bucket{instance=~\"$instance\",route!~\"/metrics|/api/v2/ready|/api/v2/health\"}[5m])))",
          "legendFormat": "{{route}}",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 5,
      "type": "timeseries",
      "title": "Requests in flight (excluding the scrape)",
      "gridPos": {
        "x": 0,
        "y": 12,
        "w": 12,
        "h": 6
      },
      "targets": [
        {
          "expr": "sum by (instance) (atlas_http_requests_in_flight{instance=~\"$instance\"}) - 1",
          "legendFormat": "{{instance}}",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 6,
      "type": "timeseries",
      "title": "Error classes per second",
      "gridPos": {
        "x": 12,
        "y": 12,
        "w": 12,
        "h": 6
      },
      "targets": [
        {
          "expr": "sum by (class) (rate(atlas_http_request_errors_total{instance=~\"$instance\"}[5m]))",
          "legendFormat": "{{class}}",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    },
    {
      "id": 7,
      "type": "timeseries",
      "title": "Scrape cost by collector (seconds)",
      "gridPos": {
        "x": 0,
        "y": 18,
        "w": 24,
        "h": 6
      },
      "targets": [
        {
          "expr": "atlas_collector_duration_seconds{instance=~\"$instance\"}",
          "legendFormat": "{{collector}}",
          "datasource": "${DS_PROMETHEUS}"
        }
      ],
      "datasource": "${DS_PROMETHEUS}"
    }
  ]
}
```

### Queries and alerts for the service measurements (#70-#76)

Examples using only the families above; tune thresholds against real traffic. Counters are per process unless
`ATLAS_METRICS_DIR` is set, so aggregate with `sum by (...)` over instances before dividing.

```promql
# Federation: pulled pages by outcome, refused pages by class, useful throughput, stage p95, bytes
sum by (outcome) (rate(atlas_federation_batches_total[15m]))
sum by (reason) (increase(atlas_federation_verification_failures_total[1h]))
sum by (result) (rate(atlas_federation_entries_total{result=~"retained|applied|duplicate"}[15m]))
histogram_quantile(0.95, sum by (le, stage) (rate(atlas_federation_batch_duration_seconds_bucket[30m])))
sum(rate(atlas_federation_received_bytes_total[15m]))
# Federation: share of pulls that failed for a transport reason versus a verification reason, replays, open work per origin
sum(rate(atlas_federation_batches_total{outcome=~"timeout|transport_error|http_error"}[15m])) / sum(rate(atlas_federation_batches_total[15m]))
sum(rate(atlas_federation_entries_total{result="duplicate"}[1h])) / sum(rate(atlas_federation_entries_total{result="received"}[1h]))
max by (node_id) (atlas_sync_open_failures)
max by (node_id) (atlas_sync_upstream_head{head="observed"} - ignoring (head) atlas_sync_upstream_head{head="applied"})

# Providers: lookups by outcome, p95 (lookup, then single attempt), timeout share, cache hit ratio, calls held back, quota left
sum by (provider, outcome) (rate(atlas_provider_calls_total[15m]))
histogram_quantile(0.95, sum by (le, provider) (rate(atlas_provider_call_duration_seconds_bucket{outcome=~"ok|empty"}[15m])))
histogram_quantile(0.95, sum by (le, provider) (rate(atlas_provider_request_duration_seconds_bucket[15m])))
sum by (provider) (rate(atlas_provider_calls_total{outcome="timeout"}[15m])) / sum by (provider) (rate(atlas_provider_calls_total{outcome!~"cache_hit|negative_cache_hit|unavailable"}[15m]))
sum by (provider) (rate(atlas_provider_cache_requests_total{result=~"hit|negative_hit"}[1h]))
  / sum by (provider) (rate(atlas_provider_cache_requests_total[1h]))
sum by (provider, reason) (increase(atlas_provider_backoff_total[1h]))
min by (provider) (atlas_provider_rate_limit_remaining)  # as of the last call: see the quota note above

# Catalogue: share of live games with each field (a gauge per replica: max, or the ratio of sums, never a plain sum)
# (every instance reports the same rows, so the ratio is right however many are summed)
sum by (field) (atlas_catalog_field_coverage{media_type="game",state="present"})
  / sum by (field) (atlas_catalog_field_coverage{media_type="game"})
# Catalogue: live records and growth by type, relations that need repair, achievement definition completeness
max by (media_type) (atlas_catalog_entities{state="live"})
delta(max by (media_type) (atlas_catalog_entities{state="live"})[7d:1h])
max by (type) (atlas_catalog_relationships{state="unresolved"}) > 0
sum by (field) (atlas_catalog_achievement_coverage{state="present"}) / sum by (field) (atlas_catalog_achievement_coverage)
# Review backlog, and enrichment: imports by outcome, the follower queue's passes, and jobs still waiting
max by (queue) (atlas_catalog_review_pending)
sum by (outcome) (increase(atlas_enrichment_operations_total{operation="provider_import"}[1d]))
sum by (outcome) (increase(atlas_enrichment_operations_total{operation="follower_enrich"}[1h]))
max(atlas_enrichment_queue_jobs)

# Media: download failures by code, cache efficiency of /media, storage (a shared volume: max, not sum)
sum by (outcome) (increase(atlas_media_operations_total{operation="fetch",outcome!="ok"}[1h]))
sum(rate(atlas_media_cache_requests_total{route="media",result="hit"}[1h]))
  / sum(rate(atlas_media_cache_requests_total{route="media"}[1h]))
max(atlas_media_storage_bytes)
# Media, more: cache throughput by operation, fetch p95 and bytes by where they came from, origin failure share, storage errors
sum by (kind, operation, outcome) (rate(atlas_media_operations_total[15m]))
histogram_quantile(0.95, sum by (le, operation) (rate(atlas_media_operation_duration_seconds_bucket{kind="artwork"}[30m])))
sum by (source) (rate(atlas_media_transfer_bytes_total[1h]))
sum(rate(atlas_media_operations_total{operation="fetch",outcome=~"timeout|dns_failed|status_5xx"}[1h])) / sum(rate(atlas_media_operations_total{operation="fetch",outcome!~"deferred|cancelled"}[1h]))
sum by (instance) (rate(atlas_media_operations_total{operation=~"store|delete",outcome="storage_error"}[15m]))
# Media storage: free share of the filesystem per instance, growth, and what the HTTP layer served as images
atlas_media_filesystem_bytes{state="free"} / ignoring (state) atlas_media_filesystem_bytes{state="total"}
predict_linear(max(atlas_media_storage_bytes)[7d:1h], 14 * 24 * 3600)
sum(rate(atlas_http_response_bytes_total{kind="image"}[1h]))

# Database and search: statement p95 by class, contention, search p95 and the zero-result share
histogram_quantile(0.95, sum by (le, operation) (rate(atlas_database_query_duration_seconds_bucket[5m])))
sum by (class) (rate(atlas_database_errors_total{class=~"lock_timeout|deadlock|serialization"}[5m]))
histogram_quantile(0.95, sum by (le, instance) (rate(atlas_database_connection_wait_seconds_bucket[5m])))
sum by (instance) (rate(atlas_database_connection_wait_seconds_count{outcome="timeout"}[5m]))
sum(rate(atlas_database_transactions_total{outcome="contention"}[5m])) / sum(rate(atlas_database_transactions_total[5m]))
histogram_quantile(0.95, sum by (le, mode) (rate(atlas_search_duration_seconds_bucket{outcome="ok"}[5m])))
sum(rate(atlas_search_results_bucket{le="0"}[1h])) / sum(rate(atlas_search_results_count[1h]))

# Background work and mail: failures, late wake-ups, mail backlog age, delivery failure classes
sum by (operation) (increase(atlas_background_operations_total{outcome="error"}[1h]))
histogram_quantile(0.95, sum by (le, loop) (rate(atlas_background_schedule_delay_seconds_bucket[30m])))
time() - max(atlas_mail_oldest_pending_timestamp_seconds)
sum by (class) (increase(atlas_mail_deliveries_total{outcome="failed"}[1h]))

# Identity: sign-in funnel (cancellations apart from failures), consent, token failures, denied scopes, throttling
sum by (flow, outcome) (increase(atlas_identity_flows_total[1h]))
sum by (decision) (increase(atlas_oidc_consent_decisions_total[1d]))
sum by (operation, outcome) (increase(atlas_token_operations_total{outcome!="ok"}[1h]))
sum by (scope, reason) (rate(atlas_authorization_decisions_total{decision="denied"}[15m]))
sum by (operation) (rate(atlas_auth_rate_limit_decisions_total{decision="limited"}[15m]))
```

`atlas_mail_oldest_pending_timestamp_seconds` is absent when nothing is waiting, so `time() - max(...)` returns no
data (not zero) for an empty queue, and the mail alert below fires only while something is pending.

A counter that does not exist until its first event cannot be seen rising by that first event: `increase()` of a series that
appears at 1 is 0 (checked on Prometheus 2.45.3). The `increase(...) > 0` rules below (`AtlasFederationRefusingPages`,
`AtlasMediaStorageFailing`) therefore need a second event in the window, and `AtlasBackgroundTaskFailing` (`>= 3`) a
fourth. A refused pull is retried every sync interval, so `AtlasFederationRefusingPages` fires on the next one. For a
one-off event read the counter itself (`atlas_federation_verification_failures_total > 0`).

```yaml
groups:
  - name: atlas-operations
    rules:
      - alert: AtlasFederationRefusingPages
        expr: sum by (instance, reason) (increase(atlas_federation_verification_failures_total[30m])) > 0
        annotations:
          description: "Signed pages were refused ({{ $labels.reason }}). Check the peer's pinned key and history before trusting it again."
      - alert: AtlasFederationNotPulling
        # pulls were made and none succeeded. `unless`, not `== 0`: after a restart a peer that is down from the start has
        # only failure series (`ok` and `empty` do not exist until the first success), and `sum(...) == 0` of nothing is nothing
        expr: (sum by (instance) (rate(atlas_federation_batches_total[30m])) > 0) unless on (instance) (sum by (instance) (rate(atlas_federation_batches_total{outcome=~"ok|empty"}[30m])) > 0)
        for: 30m
      - alert: AtlasProviderFailing
        expr: sum by (instance, provider) (rate(atlas_provider_calls_total{outcome=~"error|timeout|unavailable"}[15m])) / sum by (instance, provider) (rate(atlas_provider_calls_total{outcome!="cancelled"}[15m])) > 0.2
        for: 15m
      - alert: AtlasProviderQuotaLow
        # the gauge is as of the last response: ignore it once the provider's own reset time has passed
        expr: (atlas_provider_rate_limit_remaining < 10) unless on (instance, provider) (atlas_provider_rate_limit_reset_timestamp_seconds <= time())
        for: 5m
      - alert: AtlasReviewBacklogGrowing
        # the gauge is per replica from the same database: compare one value with itself a day ago
        expr: max by (queue) (atlas_catalog_review_pending) > 50 and max by (queue) (atlas_catalog_review_pending) > max by (queue) (atlas_catalog_review_pending offset 1d)
        for: 6h
        annotations:
          description: "The {{ $labels.queue }} queue is above 50 and larger than yesterday. A backlog is work waiting for a curator, not an outage."
      - alert: AtlasRelationsUnresolved
        expr: max by (type) (atlas_catalog_relationships{state="unresolved"}) > 0
        for: 1h
        annotations:
          description: "Active relations point at a merged-away record; a merge should have moved them."
      - alert: AtlasEnrichmentStuck
        # jobs wait and no pass completed one for six hours. `unless`, not `== 0`: before the first completion the
        # counter has no series at all. (A counter's first increment is not seen by increase(): the first completion
        # after a restart can raise this once.) A provider outage on top shows in AtlasProviderFailing.
        expr: (max(atlas_enrichment_queue_jobs) > 0) unless (sum(increase(atlas_enrichment_operations_total{operation="follower_enrich",outcome="completed"}[6h])) > 0)
        for: 30m
        annotations:
          description: "The follower enrichment queue has waiting jobs and none completed for six hours: check the per-peer hourly allowance (deferred), the provider (failed) and the provider keys. Absent data means enrichment is off."
      - alert: AtlasDatabaseContention
        expr: sum by (instance) (rate(atlas_database_errors_total{class=~"lock_timeout|deadlock|serialization"}[5m])) > 0.1
        for: 10m
      - alert: AtlasDatabasePoolWaiting
        expr: histogram_quantile(0.95, sum by (le, instance) (rate(atlas_database_connection_wait_seconds_bucket[5m]))) > 0.25
        for: 10m
        annotations:
          description: "Requests wait for a database connection (pool saturated or the database slow to answer); compare atlas_database_pool_connections. Absent data means the pool has no queue, not that all is well."
      - alert: AtlasSearchSlow
        expr: histogram_quantile(0.95, sum by (le, instance) (rate(atlas_search_duration_seconds_bucket{outcome="ok"}[10m]))) > 1
        for: 15m
      - alert: AtlasBackgroundTaskFailing
        expr: sum by (instance, operation) (increase(atlas_background_operations_total{outcome="error"}[1h])) >= 3
      - alert: AtlasMailBacklogOld
        expr: time() - max by (instance) (atlas_mail_oldest_pending_timestamp_seconds) > 3600
        for: 15m
      - alert: AtlasRestoreDrillOverdue
        expr: (time() - max by (instance) (atlas_backup_last_restore_drill_timestamp_seconds) > 2678400) and on (instance) (atlas_backup_enabled == 1)
        annotations:
          description: "No isolated restore drill passed in 31 days: run `atlas backup drill <archive>`."
      - alert: AtlasSignInFailuresHigh
        expr: sum by (instance) (rate(atlas_identity_flows_total{outcome!~"ok|bad_credentials|provider_cancelled"}[15m])) > 0.1
        for: 15m
      - alert: AtlasMediaStorageFailing
        # a full, read-only or missing media volume: nothing new can be cached or uploaded on this instance
        expr: sum by (instance) (increase(atlas_media_operations_total{operation="store",outcome="storage_error"}[15m])) > 0
        for: 10m
        annotations:
          description: "Images cannot be written to ATLAS_MEDIA_DIR (also see AtlasMediaDegraded and the free-space rule). Uploads answer 503."
      - alert: AtlasMediaDiskLow
        # the free share of the filesystem under ATLAS_MEDIA_DIR as the OS reports it; absent when unknown
        expr: (atlas_media_filesystem_bytes{state="free"} / ignoring (state) atlas_media_filesystem_bytes{state="total"}) < 0.1
        for: 30m
      - alert: AtlasMediaOriginsFailing
        # downloads that reached an origin and failed for a reason on its side; bad images and policy refusals are not in it
        expr: sum by (instance) (rate(atlas_media_operations_total{operation="fetch",outcome=~"timeout|dns_failed|status_5xx"}[30m])) / sum by (instance) (rate(atlas_media_operations_total{operation="fetch",outcome!~"deferred|cancelled"}[30m])) > 0.5
        for: 30m
```

An operations dashboard over the same series (import it next to the service overview above):

```json
{
  "title": "Atlas operations",
  "schemaVersion": 39,
  "refresh": "1m",
  "time": {"from": "now-24h", "to": "now"},
  "panels": [
    {"id": 1, "type": "timeseries", "title": "Federation pages by outcome", "gridPos": {"x": 0, "y": 0, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (outcome) (rate(atlas_federation_batches_total[15m]))", "legendFormat": "{{outcome}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 2, "type": "timeseries", "title": "Federation stage p95 (s)", "gridPos": {"x": 12, "y": 0, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "histogram_quantile(0.95, sum by (le, stage) (rate(atlas_federation_batch_duration_seconds_bucket[30m])))", "legendFormat": "{{stage}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 3, "type": "timeseries", "title": "Provider lookups by outcome", "gridPos": {"x": 0, "y": 7, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (provider, outcome) (rate(atlas_provider_calls_total[15m]))", "legendFormat": "{{provider}} {{outcome}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 4, "type": "timeseries", "title": "Provider lookup p95 (s, lookups that went upstream)", "gridPos": {"x": 12, "y": 7, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "histogram_quantile(0.95, sum by (le, provider) (rate(atlas_provider_call_duration_seconds_bucket{outcome=~\"ok|empty\"}[15m])))", "legendFormat": "{{provider}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 5, "type": "table", "title": "Catalogue coverage (games)", "gridPos": {"x": 0, "y": 14, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "max by (field, state) (atlas_catalog_field_coverage{media_type=\"game\"})", "instant": true, "format": "table", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 6, "type": "timeseries", "title": "Media fetch failures and storage errors", "gridPos": {"x": 12, "y": 14, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (outcome) (rate(atlas_media_operations_total{operation=\"fetch\",outcome!=\"ok\"}[1h]))", "legendFormat": "{{outcome}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "sum(rate(atlas_media_operations_total{operation=~\"store|delete\",outcome=\"storage_error\"}[1h]))", "legendFormat": "storage errors", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 7, "type": "timeseries", "title": "Statement, search and connection-wait p95 (s)", "gridPos": {"x": 0, "y": 21, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "histogram_quantile(0.95, sum by (le, operation) (rate(atlas_database_query_duration_seconds_bucket[5m])))", "legendFormat": "db {{operation}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "histogram_quantile(0.95, sum by (le, mode) (rate(atlas_search_duration_seconds_bucket{outcome=\"ok\"}[5m])))", "legendFormat": "search {{mode}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "histogram_quantile(0.95, sum by (le) (rate(atlas_database_connection_wait_seconds_bucket[5m])))", "legendFormat": "connection wait", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 8, "type": "timeseries", "title": "Background failures and mail backlog age", "gridPos": {"x": 12, "y": 21, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (operation) (increase(atlas_background_operations_total{outcome=\"error\"}[1h]))", "legendFormat": "{{operation}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "time() - max(atlas_mail_oldest_pending_timestamp_seconds)", "legendFormat": "oldest mail (s)", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 9, "type": "timeseries", "title": "Sign-in outcomes", "gridPos": {"x": 0, "y": 28, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (flow, outcome) (increase(atlas_identity_flows_total[1h]))", "legendFormat": "{{flow}} {{outcome}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 10, "type": "timeseries", "title": "Denied API requests by scope", "gridPos": {"x": 12, "y": 28, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (scope, reason) (rate(atlas_authorization_decisions_total{decision=\"denied\"}[15m]))", "legendFormat": "{{scope}} {{reason}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 11, "type": "timeseries", "title": "Share of live games with each field", "gridPos": {"x": 0, "y": 35, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (field) (atlas_catalog_field_coverage{media_type=\"game\",state=\"present\"}) / sum by (field) (atlas_catalog_field_coverage{media_type=\"game\"})", "legendFormat": "{{field}}", "datasource": "${DS_PROMETHEUS}"}]},
    {"id": 12, "type": "timeseries", "title": "Enrichment passes, review backlog and queue", "gridPos": {"x": 12, "y": 35, "w": 12, "h": 7},
     "datasource": "${DS_PROMETHEUS}",
     "targets": [{"expr": "sum by (operation, outcome) (increase(atlas_enrichment_operations_total[1h]))", "legendFormat": "{{operation}} {{outcome}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "max by (queue) (atlas_catalog_review_pending)", "legendFormat": "review {{queue}}", "datasource": "${DS_PROMETHEUS}"},
                 {"expr": "max(atlas_enrichment_queue_jobs)", "legendFormat": "queued jobs", "datasource": "${DS_PROMETHEUS}"}]}
  ]
}
```

These are monitoring aids and prove no objective: a counter shows what one process observed, a drill timestamp shows
that one isolated restore passed, and neither is a measured recovery time.

See [Release verification](release-verification.md) for repeatable topology/restore drills.
