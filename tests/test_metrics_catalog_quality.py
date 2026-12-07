"""Catalogue quality and enrichment metrics (#72): what the `catalog` collector and the enrichment counters say on
real data, and what they leave out.

`test_metrics_instrumentation.py` has the first denominator test and the one-import-per-count test. This file adds the
rest of the issue's contract: absent versus zero on an empty or disabled feature, every relationship and
achievement state, the review queues, merged records, the bounded cost and label set of the collector, the follower
enrichment queue (queued, completed, failed, dropped, deferred, skipped) and what a disabled recorder leaves alone.
Everything runs on real rows (SQLite) and real nodes; nothing touches the network.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, update

from atlas import accounts, catalog_metrics, custom, enrich, facets, importer, instruments, metrics, relations, service
from atlas.metrics import REGISTRY
from atlas.models import Canonical, FieldConflict, NodeState, Proposal, Relation, ReviewItem
from atlas.providers import ProviderError

from .conftest import batch
from .test_c13_enrich import follower
from .test_c13_follower import curate_art, provider_only
from .test_metrics_instrumentation import (  # noqa: F401  (autouse fixtures: recorder on, background loops off)
    count,
    make_app,
    no_background_writers,
    recording,
    scrape,
    series,
)
from .test_sync_compat import Node, pull

PASSWORD = "correct horse battery staple"


def parse(lines) -> dict[str, float]:
    out = {}
    for line in lines:
        if not line.startswith("#"):
            name_labels, value = line.rsplit(" ", 1)
            out[name_labels] = float(value)
    return out


def family(got: dict[str, float], name: str) -> dict[str, float]:
    return {k: v for k, v in got.items() if k.split("{", 1)[0] == name}


def record(session, ctx, title, media_type=None, source="curator", **fields):
    custom.seed(session)
    [res] = service.ingest(session, ctx, batch(source, [{"external_id": title, "title": title, **fields}]),
                           curator=True, media_type=media_type)
    session.commit()
    return res.canonical_id


# ---- absent is not zero --------------------------------------------------------------------------------------

def test_an_empty_catalogue_exports_no_coverage_and_no_zero_denominators(session):
    got = parse(catalog_metrics.lines(session))
    for name in ("atlas_catalog_entities", "atlas_catalog_field_coverage", "atlas_catalog_relationships",
                 "atlas_catalog_achievement_coverage"):
        assert family(got, name) == {}, name  # nothing to measure: no series, so no 0/0 ratio and no "all missing"
    # a table that exists and has no rows really holds zero: these are counts, not coverage of something
    assert set(family(got, "atlas_catalog_achievement_definitions").values()) == {0.0}
    assert family(got, "atlas_catalog_review_pending") == {
        f'atlas_catalog_review_pending{{queue="{q}"}}': 0.0 for q in ("match_review", "proposal", "field_conflict")}


def test_a_fresh_node_scrapes_without_a_queue_gauge_or_enrichment_counters(tmp_path):
    body = scrape(make_app(tmp_path))
    assert "atlas_catalog_review_pending" in body and 'atlas_collector_success{collector="catalog"} 1' in body
    assert "atlas_enrichment_queue_jobs" not in body  # the feature is off: no queue, not an empty one
    assert "atlas_enrichment_operations_total{" not in body  # nothing has been enriched: no series


# ---- coverage ------------------------------------------------------------------------------------------------

def test_field_coverage_counts_live_records_only_and_applies_fields_to_the_types_that_have_them(session, ctx):
    full = record(session, ctx, "Full Game", release_date="2011-04-19",
                  facts={"description": "A long text", "developer": "Dev", "publisher": "Pub"})
    bare = record(session, ctx, "Bare Game")
    record(session, ctx, "Blank Text Game", facts={"description": "", "developer": ""})
    gone = record(session, ctx, "Merged Away", facts={"description": "Merged-away text"})
    service.merge_canonicals(session, ctx, gone, bare)
    book = record(session, ctx, "A Novel", media_type="book", source="manual", ext={"book": {
        "authors": [{"name": "Ione Marsh", "role": "author"}]}})
    record(session, ctx, "No Credits Book", media_type="book")
    session.commit()
    got = parse(catalog_metrics.lines(session))

    def cov(media_type, field, state):
        return got.get(f'atlas_catalog_field_coverage{{media_type="{media_type}",field="{field}",state="{state}"}}')

    assert got['atlas_catalog_entities{media_type="game",state="live"}'] == 3
    assert got['atlas_catalog_entities{media_type="game",state="merged"}'] == 1
    # the survivor of a merge keeps what the merged-away record said; an empty text counts as missing
    assert (cov("game", "description", "present"), cov("game", "description", "missing")) == (2, 1)
    assert (cov("game", "developer", "present"), cov("game", "developer", "missing")) == (1, 2)
    assert (cov("game", "release_date", "present"), cov("game", "release_date", "missing")) == (1, 2)
    assert (cov("book", "authors", "present"), cov("book", "authors", "missing")) == (1, 1)
    # not applicable is absent, never "all missing": authors are a book's credits, achievements a game's
    assert cov("game", "authors", "missing") is None and cov("book", "achievements", "missing") is None
    assert cov("game", "achievements", "missing") == 3
    for key, total in ((k, v) for k, v in got.items() if k.startswith("atlas_catalog_entities") and "live" in k):
        group = re.search(r'media_type="(\w+)"', key).group(1)
        for field in catalog_metrics.FIELDS:
            present, missing = cov(group, field, "present"), cov(group, field, "missing")
            if present is not None:
                assert present + missing == total, (group, field)
    assert full and book  # records exist; the text of their fields is never exported
    assert not any(word in "".join(got) for word in ("Full Game", "A long text", "Ione", "Marsh", "Dev", "Pub"))


def test_custom_media_types_are_one_group_whatever_their_names(session, ctx):
    custom.seed(session)
    for n in range(40):
        custom.save_type(session, ctx, f"board_game_{n}", f"Board game {n}")
        service.ingest(session, ctx, batch("curator", [{"external_id": str(n), "title": f"Board {n}"}]),
                       curator=True, media_type=f"board_game_{n}")
    session.commit()
    got = parse(catalog_metrics.lines(session))
    assert got['atlas_catalog_entities{media_type="custom",state="live"}'] == 40
    assert not any("board_game" in key for key in got)
    assert {re.search(r'media_type="(\w+)"', k).group(1) for k in got if "media_type=" in k} <= set(
        catalog_metrics.MEDIA_GROUPS)


# ---- relationships -------------------------------------------------------------------------------------------

def test_relationship_states_and_the_fold_of_unknown_types(session, ctx):
    base, dlc, other, extra = (record(session, ctx, t) for t in ("Base", "Base Extra", "Other", "Other Extra"))
    relations.add(session, ctx, dlc, base, "dlc_of")
    gone_row, _ = relations.add(session, ctx, extra, other, "dlc_of")
    relations.end(session, ctx, extra, other, "dlc_of")
    session.add(Relation(from_id=other, to_id=base, type="sequel_of", source="future"))  # a type this release lacks
    session.commit()
    got = parse(catalog_metrics.lines(session))
    rel = family(got, "atlas_catalog_relationships")
    assert rel['atlas_catalog_relationships{type="dlc_of",state="active"}'] == 1
    assert rel['atlas_catalog_relationships{type="dlc_of",state="ended"}'] == 1
    assert rel['atlas_catalog_relationships{type="dlc_of",state="unresolved"}'] == 0
    assert rel['atlas_catalog_relationships{type="other",state="active"}'] == 1
    assert not any("sequel_of" in k for k in rel) and gone_row.id not in "".join(rel)  # types fold; ids never shown


def test_an_ordinary_merge_leaves_no_unresolved_relation_but_a_dangling_endpoint_is_counted(session, ctx):
    base, dlc, dup = (record(session, ctx, t) for t in ("Base", "Base Extra", "Base Duplicate"))
    relations.add(session, ctx, dlc, dup, "dlc_of")
    session.commit()
    service.merge_canonicals(session, ctx, dup, base)  # the relation moves to the survivor
    session.commit()
    rel = family(parse(catalog_metrics.lines(session)), "atlas_catalog_relationships")
    assert rel['atlas_catalog_relationships{type="dlc_of",state="active"}'] == 1
    assert rel['atlas_catalog_relationships{type="dlc_of",state="unresolved"}'] == 0

    # the defect the state exists for: an active relation whose endpoint was merged away without moving it
    session.execute(update(Canonical).where(Canonical.id == base).values(merged_into=dlc))
    session.commit()
    rel = family(parse(catalog_metrics.lines(session)), "atlas_catalog_relationships")
    assert rel['atlas_catalog_relationships{type="dlc_of",state="unresolved"}'] == 1
    assert rel['atlas_catalog_relationships{type="dlc_of",state="active"}'] == 0  # the states do not overlap


# ---- achievement definitions ---------------------------------------------------------------------------------

def test_achievement_definitions_and_their_completeness_never_count_players(session, ctx):
    cid = record(session, ctx, "Achiever")
    facets.set_achievements(session, ctx, cid, "steam", [
        {"name": "Complete", "description": "Do it", "icon_url": "https://cdn.example/a.png", "global_percent": 12.5,
         "status": "active"},
        {"name": "No Text", "icon_url": "https://cdn.example/b.png"},
        {"name": "Going Away", "description": "Gone soon", "status": "unobtainable"},
    ])
    facets.set_achievements(session, ctx, cid, "steam", [
        {"name": "Complete", "description": "Do it", "icon_url": "https://cdn.example/a.png", "global_percent": 12.5,
         "status": "active"},
        {"name": "No Text", "icon_url": "https://cdn.example/b.png"},
    ])  # "Going Away" is no longer listed: retired
    session.commit()
    got = parse(catalog_metrics.lines(session))
    states = family(got, "atlas_catalog_achievement_definitions")
    assert states == {'atlas_catalog_achievement_definitions{state="active"}': 1,
                      'atlas_catalog_achievement_definitions{state="unobtainable"}': 0,
                      'atlas_catalog_achievement_definitions{state="unknown"}': 1,
                      'atlas_catalog_achievement_definitions{state="retired"}': 1}
    cov = family(got, "atlas_catalog_achievement_coverage")  # over the 2 definitions a source still lists
    assert cov == {
        'atlas_catalog_achievement_coverage{field="description",state="present"}': 1,
        'atlas_catalog_achievement_coverage{field="description",state="missing"}': 1,
        'atlas_catalog_achievement_coverage{field="icon",state="present"}': 2,
        'atlas_catalog_achievement_coverage{field="icon",state="missing"}': 0,
        'atlas_catalog_achievement_coverage{field="rarity",state="present"}': 1,
        'atlas_catalog_achievement_coverage{field="rarity",state="missing"}': 1}
    assert not any(word in "".join(got) for word in ("Complete", "No Text", "cdn.example", "steam"))


# ---- review backlog ------------------------------------------------------------------------------------------

def test_review_pending_counts_open_work_only(session, ctx, settings):
    a, b = record(session, ctx, "Review A"), record(session, ctx, "Review B")
    user = accounts.register(session, settings, "proposer", PASSWORD)
    session.add_all([
        ReviewItem(kind="possible_duplicate", canonical_id=a, status="open"),
        ReviewItem(kind="possible_duplicate", canonical_id=b, status="open"),
        ReviewItem(kind="possible_duplicate", canonical_id=a, status="dismissed"),
        Proposal(kind="edit", canonical_id=a, proposer_id=user.id, payload={}, status="pending"),
        Proposal(kind="edit", canonical_id=a, proposer_id=user.id, payload={}, status="approved"),
        FieldConflict(canonical_id=a, field="developer")])
    session.commit()
    got = family(parse(catalog_metrics.lines(session)), "atlas_catalog_review_pending")
    assert got == {'atlas_catalog_review_pending{queue="match_review"}': 2,
                   'atlas_catalog_review_pending{queue="proposal"}': 1,
                   'atlas_catalog_review_pending{queue="field_conflict"}': 1}


# ---- cost and cardinality ------------------------------------------------------------------------------------

def statements(session, fn) -> list[str]:
    seen: list[str] = []

    def record_it(conn, cursor, statement, *args):
        seen.append(statement)

    engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record_it)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", record_it)
    return seen


def test_the_collector_runs_a_fixed_number_of_queries_whatever_the_catalogue_size(session, ctx):
    for n in range(3):
        record(session, ctx, f"Small {n}", facts={"developer": "Dev"})
    small = statements(session, lambda: catalog_metrics.lines(session))
    for n in range(60):
        record(session, ctx, f"Large {n}", facts={"developer": "Dev"}, release_date="2020-01-01")
    large = statements(session, lambda: catalog_metrics.lines(session))
    assert len(small) == len(large) <= 20  # grouped counts: never one query per record, type or achievement
    assert all(s.lstrip().upper().startswith("SELECT") for s in large)  # read-only


def test_the_collector_series_count_is_bounded_by_fixed_enums_not_by_the_data(session, ctx):
    custom.seed(session)
    for n in range(30):
        custom.save_type(session, ctx, f"extra_{n}", f"Extra {n}")
        record(session, ctx, f"Thing {n}", media_type=f"extra_{n}")
    for media_type in custom.BUILTIN_MEDIA_TYPES:
        record(session, ctx, f"Built-in {media_type}", media_type=media_type)
    session.commit()
    lines = [line for line in catalog_metrics.lines(session) if not line.startswith("#")]
    per_family: dict[str, int] = {}
    for line in lines:
        name = line.split("{", 1)[0].split(" ", 1)[0]
        per_family[name] = per_family.get(name, 0) + 1
    groups = len(catalog_metrics.MEDIA_GROUPS)
    applicable = sum(groups if applies is None else len(set(applies) & set(catalog_metrics.MEDIA_GROUPS))
                     for applies in catalog_metrics.FIELDS.values())
    assert per_family["atlas_catalog_entities"] == 2 * groups
    assert per_family["atlas_catalog_field_coverage"] == 2 * applicable
    assert max(per_family.values()) <= 2 * groups * len(catalog_metrics.FIELDS) <= 2_500  # tests/test_metrics_catalogue
    assert not any("extra_" in line for line in lines)


# ---- the scrape ----------------------------------------------------------------------------------------------

def test_a_failing_queue_count_drops_the_whole_catalogue_collector_and_nothing_else(tmp_path, monkeypatch):
    def broken(session, settings):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(catalog_metrics, "enrichment_lines", broken)
    body = scrape(make_app(tmp_path))
    assert 'atlas_collector_success{collector="catalog"} 0' in body
    assert "atlas_catalog_entities" not in body and "atlas_catalog_review_pending" not in body  # all or nothing
    assert 'atlas_collector_success{collector="readiness"} 1' in body and "secret detail" not in body


# ---- enrichment: one import ----------------------------------------------------------------------------------

def test_importing_the_same_provider_record_twice_is_created_then_unchanged(tmp_path):
    node, steam = follower(tmp_path)
    for _ in range(2):
        with node.st.maker() as s:
            importer.import_from_provider(node.st, s, "steam", "1962700")
            s.commit()
    assert steam.fetched == ["1962700"]  # the second import was answered from the provider cache, same payload
    assert series(instruments.enrichment) == {("provider_import", "created"): 1, ("provider_import", "unchanged"): 1}


@pytest.mark.parametrize("error", [ProviderError("boom"), RuntimeError("secret detail")])
def test_a_failed_import_is_counted_failed_and_the_error_still_reaches_the_caller(tmp_path, error):
    node, steam = follower(tmp_path)

    def broken(client, external_id):
        raise error

    steam.fetch = broken
    with node.st.maker() as s, pytest.raises(type(error)):
        importer.import_from_provider(node.st, s, "steam", "1962700")
    assert series(instruments.enrichment) == {("provider_import", "failed"): 1}
    # no label ever carries the error text, the provider id or the record
    assert all("secret" not in v and "1962700" not in v for key in series(instruments.enrichment) for v in key)


# ---- enrichment: the follower queue --------------------------------------------------------------------------

def queue_counts() -> dict[str, float]:
    return {outcome: v for (op, outcome), v in series(instruments.enrichment).items() if op == "follower_enrich"}


def test_the_follower_queue_counts_queued_skipped_completed_deferred_and_failed(tmp_path):
    authority = Node(tmp_path, "authority", "authority")
    for n in range(3):
        curate_art(authority, provider_only(authority, f"Game {n}", str(500 + n)))
    curate_art(authority, provider_only(authority, "Odd id", "12ab"))
    mirror, steam = follower(tmp_path, sync_enrich_per_peer_per_hour=2, metrics_enabled=True)
    pull(mirror, authority)
    assert queue_counts() == {"queued": 3, "skipped": 1}  # "12ab" is not an id Steam accepts

    now = datetime(2026, 11, 7, 12, 5, tzinfo=UTC)
    assert enrich.run(mirror.st.maker, mirror.st, now=now) == {"fetched": 2, "dropped": 0, "deferred": 1, "failed": 0}
    assert queue_counts() == {"queued": 3, "skipped": 1, "completed": 2, "deferred": 1}
    body = scrape(mirror.app)
    assert "atlas_enrichment_queue_jobs 1" in body  # the deferred job is still waiting

    def unavailable(client, external_id):
        raise ProviderError("down")

    steam.fetch = unavailable
    assert enrich.run(mirror.st.maker, mirror.st, now=now + timedelta(hours=1))["failed"] == 1
    assert queue_counts()["failed"] == 1 and series(instruments.enrichment)[("provider_import", "failed")] == 1
    assert "atlas_enrichment_queue_jobs 1" in scrape(mirror.app)  # a failed job stays queued; counting it again is a pass


def test_a_job_whose_record_vanished_is_dropped_and_leaves_the_queue(tmp_path):
    authority = Node(tmp_path, "authority", "authority")
    curate_art(authority, provider_only(authority, "Game", "500"))
    mirror, _ = follower(tmp_path)
    pull(mirror, authority)
    with mirror.st.maker() as s:
        for key, job in enrich.pending(s):
            s.get(NodeState, key).value = json.dumps({**job, "cid": "atlas:" + "0" * 26})
        s.commit()
    assert enrich.run(mirror.st.maker, mirror.st)["dropped"] == 1
    assert queue_counts() == {"queued": 1, "dropped": 1}
    with mirror.st.maker() as s:
        assert enrich.pending(s) == []


def test_a_node_with_enrichment_off_queues_nothing_counts_nothing_and_has_no_queue_gauge(tmp_path):
    authority = Node(tmp_path, "authority", "authority")
    curate_art(authority, provider_only(authority, "Game", "500"))
    mirror = Node(tmp_path, "mirror", "mirror", metrics_enabled=True)
    pull(mirror, authority)
    assert enrich.run(mirror.st.maker, mirror.st) == {"fetched": 0, "dropped": 0, "deferred": 0, "failed": 0}
    assert queue_counts() == {}
    assert "atlas_enrichment_queue_jobs" not in scrape(mirror.app)


def test_disabled_metrics_record_nothing_and_do_not_change_what_the_queue_does(tmp_path):
    authority = Node(tmp_path, "authority", "authority")
    curate_art(authority, provider_only(authority, "Game", "500"))
    mirror, steam = follower(tmp_path)
    metrics.enable(False)
    try:
        REGISTRY.reset()
        pull(mirror, authority)
        assert enrich.run(mirror.st.maker, mirror.st) == {"fetched": 1, "dropped": 0, "deferred": 0, "failed": 0}
    finally:
        metrics.enable(True)
    assert steam.fetched == ["500"] and series(instruments.enrichment) == {}


def test_a_restart_forgets_the_counters_but_not_the_queue(tmp_path):
    authority = Node(tmp_path, "authority", "authority")
    curate_art(authority, provider_only(authority, "Game", "500"))
    mirror, _ = follower(tmp_path, metrics_enabled=True)
    pull(mirror, authority)
    assert queue_counts() == {"queued": 1}
    REGISTRY.reset()  # the process restarts: rate() and increase() treat the drop as a reset
    assert queue_counts() == {}
    assert "atlas_enrichment_queue_jobs 1" in scrape(mirror.app)  # the jobs live in the database


def test_enrichment_labels_are_the_documented_enums_and_hostile_values_fold():
    fam = instruments.enrichment
    assert fam.labels == {"operation": ("provider_import", "follower_enrich"), "outcome": (
        "created", "matched", "review", "unchanged", "not_found", "failed", "queued", "skipped", "completed",
        "dropped", "deferred")}
    fam.inc(operation="https://evil.example/", outcome="user@example.com")
    assert series(fam) == {(metrics.OTHER, metrics.OTHER): 1}
