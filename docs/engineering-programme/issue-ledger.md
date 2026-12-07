# Issue ledger: Atlas, host and Plugins (4 December 2026, Atlas rows refreshed 7 December 2026)

State of the open issues in `obsoletelabs/unnamed_tracking_metadata` (Atlas), `Unbound-Timeline-Shelf/Unbound-Timeline-Shelf` (host) and `Unbound-Timeline-Shelf/Plugins` after the programme stack landed on `main` (Atlas up to #149, host up to #535, Plugins up to #116).

The Atlas rows were refreshed on 7 December 2026 against `main` at `30d6834` (Atlas up to #169). Host and Plugins rows were not refreshed and still describe 4 December. Where a row says "unverified", the repository and the merged PR descriptions do not show it; nothing there was run against a live deployment.

Rules used: an issue is closed only when its acceptance criteria were checked against `main` and the check is cited on the issue. Anything that needs a live deployment, a live provider account, a reporter's confirmation, or an owner decision stays open and is listed here with what is missing. Nothing in this pass touched a production deployment or data.

## Atlas

### Closed in this pass (evidence is in each issue's closing comment)

| Issue | Outcome |
| --- | --- |
| #96 resolve contract for renamed and merged records | All four acceptance items covered by `tests/test_resolve_contract.py`, `tests/test_tracking_app_contract.py` and `docs/app-integration-contract.md`; 86 tests passed with the platinum tests. |
| #98 Platinum tier | `atlas/vocab.py` `ACHIEVEMENT_TIERS`, protocol 1.2, `tests/test_vocab_platinum.py`. |
| #151 metrics double-count on insert | Not reproducible: 5 inserts on an isolated instrumented engine counted exactly 5. The extra sample in #141 CI came from another app's background thread on a process-global instrument; the test already asserts lower bounds. |
| #152 federation lab incremental sync disconnect | Does not recur: lab convergence tests passed 3 of 3 locally, and the last 7 completed lab CI runs passed. Reopen with a run link if it returns. |

### Open: fix shipped, needs the reporter or a live check

These were reported against running nodes and have no written acceptance criteria. A change that targets each is merged; I did not have a deployment to confirm them.

| Issue | Change that targets it | Missing |
| --- | --- | --- |
| #46 images do not download or show | #128 (media directory ownership, image work; draft fix tracked in #48) | Reporter confirms on a fresh authority compose stack. |
| #65 admin Import redirects out of admin, #66 user management page | #129 (admin Import and Users pages) | Reporter confirms; no automated check of the redirect was added in this pass. |
| #78 achievement and multiplayer sync, #79 / #97 achievement editor UI | #128, #129, #134 | Reporter confirms against their data. |
| #84 remotes need admin for a sync token | #129 (self-service sync tokens) | Reporter confirms a non-admin can mint one. |
| #122 nodes in groups, URL changes in groups | #109 to #112, #140, #143 | Reporter's scenario re-run on two nodes. |

### Open: implemented in part

| Issue | State |
| --- | --- |
| #69 HTTP and readiness metrics | Readiness, in-flight, response-bytes and collector-cost series shipped in #107 and #127. #159 added no series and no runtime change: regression tests (`tests/test_http_telemetry_coverage.py`) and guide text on the semantics. `atlas_http_disconnects_total` is deliberately not added: disconnects are `atlas_http_request_errors_total{class="client_disconnect"}`, and a second counter would double-count in a sum over classes (documented in `docs/guide/observability.md`). Not verified: a live Prometheus/Grafana run; the PromQL and dashboard JSON were not executed. |
| #70 federation metrics | Four of the six proposals shipped under their proposed names. `atlas_federation_transfer_bytes_total` shipped as `atlas_federation_received_bytes_total` (incoming only; outgoing is `atlas_http_response_bytes_total` for the changes route). `atlas_federation_pending_entries` is not added: the existing `atlas_sync_parked_entries`, `_quarantined_`, `_waiting_` and `_open_failures` gauges already export the deferred work per origin. Regression tests in `tests/test_metrics_federation.py` (#162; tests and docs only, no change to `atlas/`). Not met: a numeric cap on `node_id` series (the bound is the pinned list) and a live Prometheus/Grafana check; the PromQL is not parsed by `promtool`. |
| #71 provider metrics | #160: `atlas_provider_call_duration_seconds` now exists (logical lookup wall time, `outcome` = ok/empty/error/timeout/cancelled); `timeout` and `cancelled` are explicit outcomes of `atlas_provider_calls_total`, and cancellations and unexpected errors are no longer counted as `ok` attempts. Compatibility: a query that filtered `outcome="error"` for timeouts must also include `timeout` (the shipped `AtlasProviderFailing` alert was updated). `atlas_provider_retries_total` is not added because Atlas does not retry provider calls; `atlas_provider_backoff_total` is the nearest series. No conditional-cache (304) outcomes: Atlas sends no conditional requests. Not verified: PromQL, alert and dashboard against a live Prometheus/Grafana; which live providers send quota headers. |
| #74 database and search pressure | Connection wait (`atlas_database_connection_wait_seconds`) and the `contention` transaction outcome added in #161, with `tools/bench_db_metrics.py` (measured overhead roughly 0 to 8% on a seeded workload, noise-dominated; Postgres and SQLite, one container). Not exported, by design: `atlas_index_operations_total` (no search index lifecycle exists) and a `retry` transaction outcome (no database-level retry exists). Not verified: a live Prometheus scrape; the PromQL in the guide is checked for series names only, not parsed by `promtool`. |
| #72 catalogue quality and enrichment | All six proposed series exist under their proposed names (`atlas_catalog_entities`, `_field_coverage`, `_relationships`, `_achievement_definitions`, `_review_pending`, `atlas_enrichment_operations_total`; this change field coverage gained `description` and a book's `authors`, relationships an `unresolved` state, enrichment an `unchanged` outcome and the follower queue). Added: `atlas_catalog_achievement_coverage` and `atlas_enrichment_queue_jobs`. Collector cost measured on a synthetic SQLite catalogue only (about 20 ms at 2 000 records, 2 s at 200 000; Postgres not measured). Not exported because Atlas does not hold the data: an `invalid` coverage state, an enrichment queue other than the follower one, per-field provenance totals (they need a per-record scan of `explain`), multiplayer-field coverage (admin-defined names). Tests in `tests/test_metrics_catalog_quality.py`. Not verified: a live Prometheus/Grafana scrape; the guide's PromQL and alert expressions were syntax-checked with a Rust PromQL parser (`promql-parser`), never run against a Prometheus or `promtool`, and the alert thresholds are untuned. |
| #73 media and image-cache telemetry | All six proposed series exist under their proposed names (`atlas_media_operations_total`, `_operation_duration_seconds`, `_transfer_bytes_total`, `_cache_requests_total`, `_cache_evictions_total`, `_storage_bytes`), narrower than proposed where Atlas lacks the feature (below): served bytes are `atlas_http_response_bytes_total{kind="image"}`, not a media series. This change adds the `transform` (upload re-encode) and `delete` operations, uploads and the site logo as measured kinds, a `cancelled` outcome, bytes counted where they are received (so a failed or capped download shows), `atlas_media_filesystem_bytes` and artwork-row counts that no longer depend on the directory existing. Not exported because Atlas does not do it: `revalidate`, 304 accounting, `stale` and negative-cache results (it never sends a conditional request or keeps an expiry), `expired` and `pressure` evictions, a configured storage budget, thumbnails (no resize exists). Tests in `tests/test_metrics_media.py`. Found and fixed on the way: an upload to a node that cannot write to `ATLAS_MEDIA_DIR` answered 500 instead of the intended 503 because `MediaStorageError` is not an `OSError`; the admin logo upload still does (not changed). Not verified: a live Prometheus/Grafana scrape; the guide's PromQL and alert expressions were syntax-checked with a Rust PromQL parser only, thresholds untuned; a server other than uvicorn (a `pathsend`-capable one would not count served file bytes). |
| #75 background work, mail and recovery | Every series named in the issue exists in code. #168 added `scope_projection` and `upgrade_step` to the background operation allowlist (they previously folded into `other`) and a test that every operation literal in `atlas/` is allowlisted and documented. Not checked: the cardinality, partial-failure and documentation bullets one by one, and a live Prometheus scrape. |
| #76 OIDC and authorization metrics | Every series named in the issue exists in code. #169 (tests only) covers sign-in refusals (`no_account`, `browser_mismatch`, `state_expired`, `verification_failed` for DNS and timeout, `provider_refused`), the `oidc_link` flow (`ok`, `link_conflict`), `not_allowed`, and token validate/userinfo outcomes. Still not covered by tests (stated in #169): `rate_limited` flow outcome, `registration_closed`, `account_unavailable`. Not checked: a live Prometheus scrape; the remaining acceptance bullets one by one. There is no "stale consent" outcome because Atlas stores no consent to go stale (documented). |
| #34 signed automatic updates | Upgrade journal and release gates landed in #149 (C16 Z2). Signed update delivery and rollback automation are not part of it. |
| #38 store pricing | Observation model in #117; emission is disabled by design. |
| #54 more metadata sources | TheGamesDB, Open Library and Wikidata in #126; GOG, Epic, itch.io not done. |
| #63 suggest stores | Wikidata store suggestions in #126; not checked against the issue's list. |
| #33 capability negotiation | Negotiation and park/quarantine in #102 and #145 (wire 1). |

### Open: fix in review or merged without closing the issue

| Issue | State |
| --- | --- |
| #163 a pull from an unpinned origin writes `sync_*` node-state rows | Fixed by PR #165: `_note_info` moves after the pin check, so an unpinned origin is refused before any `sync_*` row is written (test: `test_an_unpinned_origin_leaves_node_state_untouched_but_a_pinned_one_keeps_its_info_hints`, which failed before the fix). Its CI `test` job was cancelled once at the 60 minute limit and passed on its one re-run; #172 raised that limit to 90 minutes. Issue closed. Also merged since: #170 (admin logo upload answers 503 when the media directory cannot be written) and #173 (the upgrade journal open is retried on lock contention). |

Test and build fixes merged since #149 that closed no issue: #154 and #158 (timing races and background writers in tests), #155 (excludes `opentelemetry-api` 1.46.0, which broke the wheel smoke test with fastapi 0.165.1), #164 (the sync startup replay is retried with 2, 5, 10 and 20 s waits when the database is locked; before, one lock timeout skipped the replay until the next restart). Who held the write lock for more than 5 s on the CI runners was not established (#158, #164).

### Open: owner decision

| Issue | Decision needed |
| --- | --- |
| #156 should a curator merge keep the survivor's own title and provider ids? | The product question left after #146. #146 is closed: #157 made the seeded duplicate the older record (explicit `source_updated_at` on both seed items), so the merged survivor in the `connectors-v1` seed reports `Lanternfall` / `LF-1001`; the resolver in `atlas/merge.py` is unchanged (newest wins on equal rank), so a real curator merge can still show the merged-away record's title if that record was observed later. #157 re-recorded `contracts/client-fixtures` and changed `SHA256SUMS`; consumers that pin them (atlas-connectors) must re-pin, and #157 lists a connector vector update (`contract/vectors/playnite.json`) in `obsoletelabs/atlas-provider-adapters` as follow-up. Whether that follow-up was done: unverified. |

### Open: not started, live access, or umbrella

#24 promote a mirror (code exists in `atlas/promotion.py`; acceptance not re-verified), #26 live Steam, RAWG and IGDB tests (needs live keys; opt-in tests were added in #126), #27 restore drill on the authority compose stack and the Proxmox LXC (compose drill added in #128; the LXC run needs that host), #32 integrations page, #35 delivery modes, #36 publisher identities, #37 hosted SaaS, and the umbrellas #1, #8 to #19, #30, #31, #41, #42, #122. None of these was closed: their acceptance criteria are broad and several need live infrastructure.

### Open: implemented, issue not closed

| Issue | State |
| --- | --- |
| #86 parent game field | Implemented as typed relations (a game, DLC, mod or modpack points at its parent): `atlas/relations.py` (C6, #116), `docs/guide/relations.md`, `tests/test_relations.py`, and `tests/test_p7_backlog.py::test_parent_game_examples_from_the_issue_are_relations`, which builds the issue's examples (a modpack of Minecraft, a mod and a DLC of Factorio) and reads them back as `parents` and `children` on `GET /api/v2/games/{id}`. The issue was still open when checked; closing it is a decision for the owner. There is no literal `parent game` field, the relation type carries the meaning. |
| #16 tracking-app integration contract (umbrella) | The incremental-changes part is done: #62 is closed by #81 (`GET /api/v2/changes`, bounded sequence cursor with `epoch` and `reset`, merge redirects), documented in `docs/guide/tracking-app.md` and covered by `tests/test_client_changes.py` and `tests/test_tracking_app_contract.py`. #16 stays open as an umbrella; the other items it lists (scopes, images and aspect ratios, tags, cache behaviour, a realistic-client integration suite) were not re-audited here, so their state is unverified. |

## Host

| Issue | State |
| --- | --- |
| #540, #543 plugin integration lane | Closed with evidence: host main and Plugins main both declare Plugin API 1.1.20 and Plugins CI on `fd2a773` passes every lifecycle job. |
| #541 refresh uses the final followed id, #542 book restore skips distinct books | Fixed in [host PR 546](https://github.com/Unbound-Timeline-Shelf/Unbound-Timeline-Shelf/pull/546) with regression tests that fail without the fix. |
| #382, #248, #398, #396, #397, #319, #464, #450, #470, #473, #474 to #480, #266, #268 | Not touched. Design briefs, feature work and audit follow-ups. |

## Plugins

Open issues are the Discord Activity programme (#28, #33, #36 to #46), the Plex and Emby plugins (#93, #94) and the manual-import epic (#103). None is implemented; none was changed. `Synchronize plugins template` fails on `main` and has failed since October (its post-sync template test fails on a version comparison, `1.1.0` against `1.1.11`); I did not investigate further and the template repository was not attached here.

## Repository settings found

- Atlas: GitHub Pages is not enabled, so `Documentation / pages` fails on every push to `main` (`Creating Pages deployment failed`, HTTP 404). The docs build and image jobs pass. Enabling Pages in the repository settings fixes it.
