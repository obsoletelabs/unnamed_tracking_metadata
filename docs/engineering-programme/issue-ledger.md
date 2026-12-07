# Issue ledger: Atlas, host and Plugins (4 December 2026)

State of the open issues in `obsoletelabs/unnamed_tracking_metadata` (Atlas), `Unbound-Timeline-Shelf/Unbound-Timeline-Shelf` (host) and `Unbound-Timeline-Shelf/Plugins` after the programme stack landed on `main` (Atlas up to #149, host up to #535, Plugins up to #116).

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
| #69 HTTP and readiness metrics | Collector extended in #107 and #127. Requested series missing from `atlas/instruments.py`: `atlas_http_disconnects_total`. |
| #70 federation metrics | Four of the six proposals shipped under their proposed names. `atlas_federation_transfer_bytes_total` shipped as `atlas_federation_received_bytes_total` (incoming only; outgoing is `atlas_http_response_bytes_total` for the changes route). `atlas_federation_pending_entries` is not added: the existing `atlas_sync_parked_entries`, `_quarantined_`, `_waiting_` and `_open_failures` gauges already export the deferred work per origin. Regression tests in `tests/test_metrics_federation.py`. Not met: a numeric cap on `node_id` series (the bound is the pinned list) and a live Prometheus/Grafana check; the PromQL is not parsed by `promtool`. |
| #71 provider metrics | Missing: `atlas_provider_call_duration_seconds`, `atlas_provider_retries_total`. |
| #74 database and search pressure | Connection wait and the `contention` transaction outcome added. Not exported, by design: `atlas_index_operations_total` (no search index lifecycle exists) and a `retry` transaction outcome (no database-level retry exists). Not verified: a live Prometheus scrape; the PromQL in the guide is checked for series names only, not parsed by `promtool`. |
| #72 catalogue quality and enrichment | All six proposed series exist under their proposed names (`atlas_catalog_entities`, `_field_coverage`, `_relationships`, `_achievement_definitions`, `_review_pending`, `atlas_enrichment_operations_total`; this change field coverage gained `description` and a book's `authors`, relationships an `unresolved` state, enrichment an `unchanged` outcome and the follower queue). Added: `atlas_catalog_achievement_coverage` and `atlas_enrichment_queue_jobs`. Collector cost measured on a synthetic SQLite catalogue only (about 20 ms at 2 000 records, 2 s at 200 000; Postgres not measured). Not exported because Atlas does not hold the data: an `invalid` coverage state, an enrichment queue other than the follower one, per-field provenance totals (they need a per-record scan of `explain`), multiplayer-field coverage (admin-defined names). Tests in `tests/test_metrics_catalog_quality.py`. Not verified: a live Prometheus/Grafana scrape; the guide's PromQL and alert expressions were syntax-checked with a Rust PromQL parser (`promql-parser`), never run against a Prometheus or `promtool`, and the alert thresholds are untuned. |
| #73 media and image-cache telemetry | All six proposed series exist under their proposed names (`atlas_media_operations_total`, `_operation_duration_seconds`, `_transfer_bytes_total`, `_cache_requests_total`, `_cache_evictions_total`, `_storage_bytes`), narrower than proposed where Atlas lacks the feature (below): served bytes are `atlas_http_response_bytes_total{kind="image"}`, not a media series. This change adds the `transform` (upload re-encode) and `delete` operations, uploads and the site logo as measured kinds, a `cancelled` outcome, bytes counted where they are received (so a failed or capped download shows), `atlas_media_filesystem_bytes` and artwork-row counts that no longer depend on the directory existing. Not exported because Atlas does not do it: `revalidate`, 304 accounting, `stale` and negative-cache results (it never sends a conditional request or keeps an expiry), `expired` and `pressure` evictions, a configured storage budget, thumbnails (no resize exists). Tests in `tests/test_metrics_media.py`. Found and fixed on the way: an upload to a node that cannot write to `ATLAS_MEDIA_DIR` answered 500 instead of the intended 503 because `MediaStorageError` is not an `OSError`; the admin logo upload still does (not changed). Not verified: a live Prometheus/Grafana scrape; the guide's PromQL and alert expressions were syntax-checked with a Rust PromQL parser only, thresholds untuned; a server other than uvicorn (a `pathsend`-capable one would not count served file bytes). |
| #75, #76 | Every series named in the issue exists in code. Not checked: the cardinality, partial-failure and documentation bullets one by one, and a live Prometheus scrape. |
| #34 signed automatic updates | Upgrade journal and release gates landed in #149 (C16 Z2). Signed update delivery and rollback automation are not part of it. |
| #38 store pricing | Observation model in #117; emission is disabled by design. |
| #54 more metadata sources | TheGamesDB, Open Library and Wikidata in #126; GOG, Epic, itch.io not done. |
| #63 suggest stores | Wikidata store suggestions in #126; not checked against the issue's list. |
| #33 capability negotiation | Negotiation and park/quarantine in #102 and #145 (wire 1). |

### Open: owner decision

| Issue | Decision needed |
| --- | --- |
| #146 merge survivor shows the duplicate's title | Root cause traced (see the comment on the issue): newest-wins on equal rank. Either seed the duplicate with an older `source_updated_at` (changes `contracts/client-fixtures`), or make a curator merge keep the survivor's identity fields (resolver change). Both change the published client fixtures. |

### Open: not started, live access, or umbrella

#24 promote a mirror (code exists in `atlas/promotion.py`; acceptance not re-verified), #26 live Steam, RAWG and IGDB tests (needs live keys; opt-in tests were added in #126), #27 restore drill on the authority compose stack and the Proxmox LXC (compose drill added in #128; the LXC run needs that host), #32 integrations page, #35 delivery modes, #36 publisher identities, #37 hosted SaaS, #86 parent game field, and the umbrellas #1, #8 to #19, #30, #31, #41, #42, #122. None of these was closed: their acceptance criteria are broad and several need live infrastructure.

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
