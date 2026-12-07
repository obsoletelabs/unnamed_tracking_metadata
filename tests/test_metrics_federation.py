"""Federation metrics (#70): what the pull path records on failure, replay, restart and when nothing is configured.

`test_metrics_instrumentation.py` covers the success path across two authorities and a relay and four rejection
classes. This file adds the rest of the contract the issue asks for: every outcome and rejection class a pull can end
in, replay (a duplicate entry), parked/quarantined entries, cancellation, disabled and empty federation, a process
restart, and that no label ever carries an origin, peer, URL or error text. Everything runs on real nodes (the app on
SQLite files) over an in-process transport; nothing touches the network.
"""

from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from sqlalchemy import select

from atlas import instruments, metrics, sync
from atlas.metrics import REGISTRY
from atlas.models import NodeState, SyncCursor

from .test_metrics_instrumentation import (  # noqa: F401  (autouse fixtures: recorder on, background loops off)
    count,
    no_background_writers,
    recording,
    scrape,
    series,
)
from .test_sync_compat import FUTURE, Node, Wire, around, observation, pull

FEDERATION_FAMILIES = (instruments.federation_batches, instruments.federation_batch_duration,
                       instruments.federation_entries, instruments.federation_bytes,
                       instruments.federation_verification)


@pytest.fixture
def net(tmp_path):
    return Node(tmp_path, "authority", "authority"), Node(tmp_path, "mirror", "mirror", metrics_enabled=True)


def trusted(authority):
    return {authority.node_id: authority.st.ctx.identity.trust_public_b64}


def pull_once(follower, wire, authority, **kw):
    with httpx.Client(transport=httpx.MockTransport(wire)) as http:
        return sync.pull_once(follower.st.maker, follower.st.ctx, http, "http://upstream", wire.upstream.token,
                              trusted=kw.pop("trusted", trusted(authority)), **kw)


def federation_lines(text):
    return [line for line in text.splitlines() if line.startswith("atlas_federation_")]


# ---- every pull ends in exactly one bounded outcome ---------------------------------------------------------

def test_each_failure_class_has_one_outcome_and_one_reason_and_changes_no_trust(net):
    authority, mirror = net
    for title in ("A", "B", "C"):
        authority.publish(title)

    # refused: the upstream speaks a wire this node does not; counted as the `protocol` reason, nothing downloaded
    wire = Wire(authority, info=lambda body: {**body, "wire": {"min": 2, "max": 3}})
    with pytest.raises(sync.SyncRefused):
        pull_once(mirror, wire, authority)
    assert count(instruments.federation_batches, follow="own", outcome="refused") == 1
    assert count(instruments.federation_verification, reason="protocol") == 1
    assert count(instruments.federation_bytes, request="changes") == 0  # no changes request was made
    assert count(instruments.federation_batch_duration, stage="fetch") == 0  # nothing was fetched: no observation

    # http_error and transport_error: the peer answered 503 / the connection failed
    def unavailable(request):
        return httpx.Response(503, json={"detail": "down"})

    with pytest.raises(httpx.HTTPStatusError), httpx.Client(transport=httpx.MockTransport(unavailable)) as http:
        sync.pull_once(mirror.st.maker, mirror.st.ctx, http, "http://upstream", authority.token,
                       trusted=trusted(authority))
    assert count(instruments.federation_batches, follow="own", outcome="http_error") == 1
    assert count(instruments.federation_bytes, request="info") > 0  # the error body still crossed the wire
    with pytest.raises(httpx.ConnectError):
        pull_once(mirror, Wire(authority, fail=lambda request: True), authority)
    assert count(instruments.federation_batches, follow="own", outcome="transport_error") == 1

    # nothing above reached the verify/apply stages, applied an entry or moved a cursor
    assert count(instruments.federation_batch_duration, stage="verify") == 0
    assert count(instruments.federation_entries, result="applied") == 0
    with mirror.st.maker() as session:
        assert list(session.scalars(select(SyncCursor))) == []

    # error: an unclassified failure is `error`, never a raw exception text
    with pytest.raises(KeyError):
        pull_once(mirror, Wire(authority, info=lambda body: {k: v for k, v in body.items() if k != "node_id"}),
                  authority)
    assert count(instruments.federation_batches, follow="own", outcome="error") == 1

    # the genuine feed still applies: no failure above changed a trust decision
    n, _ = pull(mirror, authority)
    assert n > 0 and count(instruments.federation_entries, result="applied") == n
    assert count(instruments.federation_batches, follow="own", outcome="ok") == 1
    ours = {tuple(k) for k in series(instruments.federation_batches)}
    assert {outcome for _, outcome in ours} <= set(instruments.FEDERATION_OUTCOMES)


def test_a_rewound_authority_is_a_rewind_not_a_pull_that_succeeded(net):
    authority, mirror = net
    for title in ("A", "B", "C"):
        authority.publish(title)
    pull(mirror, authority)
    before = count(instruments.federation_entries, result="applied")
    with pytest.raises(sync.SyncError, match="fork or rewind"):
        pull(mirror, authority, changes=lambda page: {**page, "head": 1})
    assert count(instruments.federation_verification, reason="rewind") == 1
    assert count(instruments.federation_batches, follow="own", outcome="rewound") == 1
    assert count(instruments.federation_entries, result="applied") == before  # nothing applied by the failing pull
    pull(mirror, authority)  # the genuine feed again clears it
    assert count(instruments.federation_batches, follow="own", outcome="empty") == 1


def test_a_changed_retained_entry_is_a_fork(net):
    """The authority's real key signs a different entry under a sequence number this node already verified."""
    from atlas import feed
    from atlas.signing import load_identity

    authority, mirror = net
    for title in ("A", "B"):
        authority.publish(title)
    pull(mirror, authority)
    with authority.st.maker() as session:
        signer = load_identity(session)
    other = observation("Forked History")

    def forked(page):
        entries = [dict(e) for e in page["entries"]]
        for e in entries:
            if e["seq"] == 3:
                digest = feed.body_hash(other)
                e.update(kind="obs", body=other, body_hash=digest, signature=signer.sign(3, "obs", digest))
        return {**page, "entries": entries}

    with pytest.raises(sync.SyncError, match="already retained entry 3 changed"):
        pull(mirror, authority, changes=forked)
    assert count(instruments.federation_verification, reason="fork") == 1
    assert count(instruments.federation_verification, reason="signature") == 0  # validly signed, still refused
    assert count(instruments.federation_batches, follow="own", outcome="fork") == 1
    assert count(instruments.federation_entries, result="applied") == 3  # only what the first pull applied


def test_a_full_backlog_is_its_own_outcome_and_downloads_nothing(tmp_path):
    authority = Node(tmp_path, "a", "authority")
    mirror = Node(tmp_path, "m", "mirror", sync_max_parked_backlog=3, sync_batch_size=2)
    authority.emit("x_future", FUTURE)
    for index in range(6):
        authority.publish(f"Behind {index}")
    pull(mirror, authority)  # downloads until the cap, then stops: the last page itself was `ok`
    full = count(instruments.federation_batches, follow="own", outcome="backlog_full")
    changes_before = count(instruments.federation_bytes, request="changes")
    pull(mirror, authority)  # paused: only the info request is made
    assert count(instruments.federation_batches, follow="own", outcome="backlog_full") == full + 1
    assert count(instruments.federation_bytes, request="changes") == changes_before
    assert count(instruments.federation_entries, result="parked") >= 1  # the entries this release cannot apply


# ---- entries: replay, parked, quarantined ------------------------------------------------------------------

def test_a_replayed_page_is_counted_as_duplicate_and_applies_nothing_twice(net):
    """Two pulls fetch the same page (a race); the second to commit finds every entry already retained."""
    authority, mirror = net
    for title in ("A", "B"):
        authority.publish(title)
    inner = {"done": False}

    def racing(request):
        response = Wire(authority)(request)
        if request.url.path.endswith("/sync/changes") and not inner["done"]:
            inner["done"] = True
            sync.pull_once(mirror.st.maker, mirror.st.ctx, httpx.Client(transport=httpx.MockTransport(Wire(authority))),
                           "http://upstream", authority.token, trusted=trusted(authority))
        return response

    with httpx.Client(transport=httpx.MockTransport(racing)) as http:
        sync.pull_once(mirror.st.maker, mirror.st.ctx, http, "http://upstream", authority.token,
                       trusted=trusted(authority))
    received = count(instruments.federation_entries, result="received")
    retained = count(instruments.federation_entries, result="retained")
    duplicate = count(instruments.federation_entries, result="duplicate")
    assert duplicate > 0 and retained == received - duplicate  # each received entry is retained once or a replay
    assert count(instruments.federation_batches, follow="own", outcome="ok") == 2
    assert sorted(mirror.titles() - {None}) == ["A", "B"]
    assert count(instruments.federation_verification, reason="fork") == 0  # an identical replay is not a fork


def test_parked_and_quarantined_entries_are_counted_apart_from_applied(net):
    authority, mirror = net
    authority.emit("obs", observation("x" * 600))  # a known entry that fails validation: retried, not parked
    around(authority, "x_future", FUTURE)  # a kind a newer release defines: held back, never skipped
    pull(mirror, authority)
    assert count(instruments.federation_entries, result="parked") >= 1
    assert count(instruments.federation_entries, result="quarantined") >= 1
    assert count(instruments.federation_entries, result="applied") >= 1
    results = {k[0] for k in series(instruments.federation_entries)}
    assert results <= set(instruments.FEDERATION_RESULTS)
    # the open work these results created is the existing `atlas_sync_*` gauges, not a second copy of it
    text = scrape(mirror.app)
    assert re.search(r'^atlas_sync_parked_entries\{node_id="[^"]+"\} [1-9]', text, re.M)
    assert re.search(r'^atlas_sync_quarantined_entries\{node_id="[^"]+"\} [1-9]', text, re.M)
    assert re.search(r'^atlas_sync_in_sync\{node_id="[^"]+"\} 0$', text, re.M)  # never in sync while work is open


# ---- cancellation and retry ---------------------------------------------------------------------------------

def test_a_cancelled_pull_records_one_error_outcome_and_a_retry_applies_normally(net):
    authority, mirror = net
    authority.publish("A")

    def cancelled(request):
        raise asyncio.CancelledError  # a BaseException: what task cancellation or an interrupt raises

    with pytest.raises(asyncio.CancelledError), httpx.Client(transport=httpx.MockTransport(cancelled)) as http:
        sync.pull_once(mirror.st.maker, mirror.st.ctx, http, "http://upstream", authority.token,
                       trusted=trusted(authority))
    assert count(instruments.federation_batches, follow="own", outcome="error") == 1
    assert sum(count(instruments.federation_batches, follow="own", outcome=o)
               for o in instruments.FEDERATION_OUTCOMES) == 1  # exactly one outcome per pull
    n, _ = pull(mirror, authority)  # the retry
    assert n > 0 and count(instruments.federation_batches, follow="own", outcome="ok") == 1


# ---- disabled, empty, restart --------------------------------------------------------------------------------

def test_a_node_that_federates_with_nobody_exports_no_federation_series_and_scrapes(net):
    _, mirror = net  # a mirror with no peer, no upstream and no pull
    text = scrape(mirror.app)
    assert federation_lines(text) == []  # unavailable is absent, never a zero
    assert "atlas_sync_cursor{" not in text and "atlas_sync_upstream_head{" not in text
    assert all(not series(family) for family in FEDERATION_FAMILIES)


def test_disabled_metrics_record_nothing_and_do_not_change_what_a_pull_does(net):
    authority, mirror = net
    authority.publish("A")
    metrics.enable(False)
    try:
        REGISTRY.reset()
        n, _ = pull(mirror, authority)
    finally:
        metrics.enable(True)
    assert n > 0 and "A" in mirror.titles()
    assert all(not series(family) for family in FEDERATION_FAMILIES)


def test_a_restart_resets_counters_but_not_authority_state_or_trust(net, tmp_path):
    authority, mirror = net
    authority.publish("A")
    pull(mirror, authority)
    assert count(instruments.federation_entries, result="applied") > 0
    heads = mirror.heads(authority)

    REGISTRY.reset()  # the process restarts: counters begin again from nothing (and `rate()` handles the reset)
    assert all(not series(family) for family in FEDERATION_FAMILIES)
    assert mirror.heads(authority) == heads  # the cursor, retained entries and verified head are in the database
    n, _ = pull(mirror, authority)
    assert n == 0 and count(instruments.federation_batches, follow="own", outcome="empty") == 1
    assert count(instruments.federation_entries, result="applied") == 0  # not re-applied, not re-counted
    # trust did not change: a wrong pin is still refused after the restart
    other = Node(tmp_path, "other", "authority")
    with pytest.raises(sync.SyncError):
        pull_once(mirror, Wire(authority), authority, trusted={authority.node_id: other.st.ctx.identity.trust_public_b64})
    assert count(instruments.federation_batches, follow="own", outcome="untrusted") == 1


# ---- cardinality and unsigned hints --------------------------------------------------------------------------

def test_an_unpinned_origin_never_becomes_a_label_and_series_sets_stay_bounded(tmp_path):
    pinned, stranger = Node(tmp_path, "pinned", "authority"), Node(tmp_path, "stranger", "authority")
    mirror = Node(tmp_path, "mirror", "mirror", metrics_enabled=True)
    pinned.publish("Pinned")
    stranger.publish("Stranger")
    pull(mirror, pinned)
    for _ in range(3):  # a hostile or misconfigured peer answers as an origin nobody pinned
        with pytest.raises(sync.SyncError):
            pull_once(mirror, Wire(stranger), pinned, trusted=trusted(pinned))
    assert count(instruments.federation_batches, follow="own", outcome="untrusted") == 3
    text = scrape(mirror.app)
    assert stranger.node_id not in text  # not a label value in any family, federation or sync
    assert pinned.node_id in text  # the pinned origin is
    with mirror.st.maker() as session:  # the keys the status collector enumerates origins from are not written
        keys = list(session.scalars(select(NodeState.key)))
        assert not [k for k in keys if stranger.node_id in k
                    and k.startswith(("sync_head:", "sync_refused:", "sync_rewound:"))]
        assert not list(session.scalars(select(SyncCursor).where(SyncCursor.upstream == stranger.node_id)))
    # the process-recorded federation families carry only the fixed enums, whatever the peers answered
    for line in federation_lines(text):
        for _key, value in re.findall(r'(\w+)="([^"]*)"', line):
            assert value in (*instruments.FEDERATION_OUTCOMES, *instruments.FEDERATION_RESULTS,
                             *instruments.VERIFICATION_REASONS, "own", "relayed", "fetch", "verify", "apply",
                             "info", "changes") or re.fullmatch(r"[0-9.]+|\+Inf", value), line
        assert "node_id" not in line and "http" not in line and "peer" not in line
    worst = sum(len(family.snapshot()["series"]) for family in FEDERATION_FAMILIES)
    assert worst <= 2 * len(instruments.FEDERATION_OUTCOMES) + 3 * 20 + 40  # far below the allowlist product


def test_an_unpinned_origin_leaves_node_state_untouched_but_a_pinned_one_keeps_its_info_hints(tmp_path):
    """#163: the unsigned `/sync/info` hints (`introduced_through`, `media_withheld`, `records`) are remembered per
    feed for display, but only for an origin whose key is pinned. A refused, unpinned origin writes no row at all,
    so a peer address answering under ever-new ids cannot grow `node_state` with keys it chose."""
    pinned, stranger = Node(tmp_path, "pinned", "authority"), Node(tmp_path, "stranger", "authority")
    mirror = Node(tmp_path, "mirror", "mirror")
    pinned.publish("Pinned")
    stranger.publish("Stranger")

    def hints(body):
        return {**body, "introduced_through": 1, "media_withheld": 2,
                "records": {"live": 3, "introduced": 2, "not_federated": 1}}

    def state():
        with mirror.st.maker() as session:
            return dict(session.execute(select(NodeState.key, NodeState.value)).all())

    # control: a pinned origin's hints are still remembered, exactly as before
    pull_once(mirror, Wire(pinned, info=hints), pinned)
    after_pinned = state()
    assert after_pinned["sync_introduced_through:" + pinned.node_id] == "1"
    assert after_pinned["sync_media_withheld:" + pinned.node_id] == "2"
    assert after_pinned["sync_records:" + pinned.node_id] == '{"introduced": 2, "live": 3, "not_federated": 1}'

    for _ in range(3):  # an origin nobody pinned, with every hint populated
        with pytest.raises(sync.SyncError):
            pull_once(mirror, Wire(stranger, info=hints), pinned, trusted=trusted(pinned))
    assert state() == after_pinned  # nothing written, nothing deleted
    assert not [k for k in state() if stranger.node_id in k]


def test_the_observed_head_is_a_hint_and_never_the_applied_state(net):
    authority, mirror = net
    for title in ("One", "Two"):
        authority.publish(title)
    # the authority advertises head 3 but this page carries only the first entry: a hint the node cannot verify
    pull(mirror, authority, changes=lambda page: {**page, "entries": page["entries"][:1]})
    text = scrape(mirror.app)
    origin = authority.node_id

    def head(name):
        return float(re.search(rf'^atlas_sync_upstream_head{{node_id="{origin}",head="{name}"}} (\S+)$', text,
                               re.M).group(1))

    assert head("observed") > head("verified") == head("applied")  # the unsigned claim is its own series
    assert re.search(rf'^atlas_sync_in_sync{{node_id="{origin}"}} 0$', text, re.M)
    # and a pull that ended `ok` did not make it fresh: the batch counter says nothing about what the origin holds
    assert count(instruments.federation_batches, follow="own", outcome="ok") == 1
