"""#69 regression coverage for the pieces the first telemetry change left implicit: response bytes, an unavailable
readiness result, the cached-collector refresh cycle, and what several workers (and a restart) do to the HTTP series."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from atlas import instruments, metrics, readiness
from atlas.metrics import REGISTRY
from atlas.observability import MAX_ROUTE_LABELS, RESPONSE_KINDS, Stats, response_kind

from .test_http_telemetry import make_app, run_asgi, scraper, series


@pytest.fixture(autouse=True)
def recording():
    was = metrics.ENABLED
    metrics.enable()
    REGISTRY.reset()
    yield
    REGISTRY.reset()
    metrics.enable(was)


def route_app(path, chunks, content_type=b"application/json", then=None):
    """An ASGI app that matched route template `path` and answers with `chunks` (then optionally raises)."""

    async def app(scope, receive, send):
        scope["route"] = SimpleNamespace(path=path)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", content_type)]})
        for i, chunk in enumerate(chunks):
            await send({"type": "http.response.body", "body": chunk, "more_body": i < len(chunks) - 1 or bool(then)})
        if then:
            raise then

    return app


# ---- atlas_http_response_bytes_total ---------------------------------------------------------------------

def test_response_bytes_are_counted_by_route_template_and_kind_across_chunks():
    stats, go = run_asgi(route_app("/game/{cid}", [b"abc", b"defg"], b"application/json; charset=utf-8"))
    asyncio.run(go())
    assert dict(stats.bytes) == {("/game/{cid}", "json"): 7}


def test_a_response_cut_short_counts_the_bytes_that_were_sent_and_is_a_disconnect():
    stats, go = run_asgi(route_app("/img/{id}", [b"12345"], b"image/png", then=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(go())
    assert dict(stats.bytes) == {("/img/{id}", "image"): 5}
    assert stats.errors["client_disconnect"] == 1 and stats.in_flight == 0
    assert stats.counts[("GET", "/img/{id}", "200")] == 1  # the status the client already saw, not a 500


def test_an_empty_body_creates_no_series_and_every_label_value_is_from_a_closed_set():
    stats, go = run_asgi(route_app("/empty", [b""]))
    asyncio.run(go())
    assert dict(stats.bytes) == {}
    body = {name: fam for name, fam in stats.families().items()}["atlas_http_response_bytes_total"]
    assert body["type"] == "counter" and body["labels"] == ["route", "kind"] and body["series"] == []


@pytest.mark.parametrize("content_type, kind", [
    (b"text/html; charset=utf-8", "html"), (b"application/json", "json"), (b"application/problem+json", "json"),
    (b"image/webp", "image"), (b"text/plain", "text"), (b"text/csv", "text"), (b"application/octet-stream", "other"),
    (b"", "other"), (b"\xff\xfe garbage", "other"), (b"x" * 5000, "other")])
def test_response_kind_is_a_closed_enum(content_type, kind):
    assert response_kind(content_type) == kind and kind in RESPONSE_KINDS


def test_the_bytes_route_label_obeys_the_route_budget():
    stats = Stats()
    for n in range(MAX_ROUTE_LABELS):
        stats.observe("GET", f"/r{n}", 200, 0.001, sent_bytes=1, kind="json")
    stats.observe("GET", "/one-too-many", 200, 0.001, sent_bytes=10, kind="no-such-kind")
    routes = {route for route, _ in stats.bytes}
    assert len(routes) == MAX_ROUTE_LABELS + 1 and "other" in routes and "/one-too-many" not in routes
    assert stats.bytes[("other", "other")] == 10  # an unknown kind folds into `other` as well


def test_scrape_reports_bytes_for_the_template_without_the_query_string(tmp_path):
    app = make_app(tmp_path)
    headers = scraper(app)
    with TestClient(app) as c:
        assert c.get("/api/v2/health?token=do-not-leak&q=secret-title").status_code == 200
        body = c.get("/metrics", headers=headers).text
    sent = series(body, "atlas_http_response_bytes_total")
    assert sent['{route="/api/v2/health",kind="json"}'] > 0
    assert "do-not-leak" not in body and "secret-title" not in body
    kinds = {key.split('kind="')[1].rstrip('"}') for key in sent}
    assert kinds <= set(RESPONSE_KINDS)


# ---- atlas_ready: unavailable is not "not ready" ----------------------------------------------------------

def test_a_readiness_collector_that_cannot_run_leaves_atlas_ready_absent_not_zero(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    headers = scraper(app)
    real = readiness.check

    def broken(session, settings):
        raise RuntimeError("secret-readiness-detail")

    with TestClient(app) as c:
        assert "atlas_ready 1" in c.get("/metrics", headers=headers).text
        monkeypatch.setattr(readiness, "check", broken)
        response = c.get("/metrics", headers=headers)
        body = response.text
        assert response.status_code == 200
        assert 'atlas_collector_success{collector="readiness"} 0' in body
        for name in ("atlas_ready ", "atlas_ready{", "atlas_ready_check", "atlas_schema_state"):
            assert name not in body, name  # absent: a scraper must not read the failure as "ready" or "0"
        assert "atlas_http_requests_total{" in body and "atlas_feed_head 0" in body
        assert "secret-readiness-detail" not in body
        monkeypatch.setattr(readiness, "check", real)
        assert "atlas_ready 1" in c.get("/metrics", headers=headers).text


# ---- cached collectors: refresh cycle, retry and single-flight -------------------------------------------

def stats_with_cache(monkeypatch, behaviour):
    stats = Stats()
    stats.settings = SimpleNamespace(metrics_cache_seconds=1000, metrics_dir=None)
    calls = []

    def catalog(self, state, session):
        calls.append(1)
        return behaviour(len(calls))

    monkeypatch.setattr(Stats, "_catalog", catalog)
    return stats, calls


def refreshes(outcome):
    return instruments.collector_refresh.value(collector="catalog", outcome=outcome)[2]


def test_a_cached_collector_refreshes_once_per_period_and_is_timed_only_when_it_refreshes(monkeypatch):
    stats, calls = stats_with_cache(monkeypatch, lambda n: [f"atlas_catalog_x {n}"])
    assert stats._run("catalog", None, None) == (["atlas_catalog_x 1"], 0.0)
    lines, age = stats._run("catalog", None, None)
    assert lines == ["atlas_catalog_x 1"] and age is not None and age > 0 and len(calls) == 1
    assert refreshes("ok") == 1  # the cache hit did not add a refresh sample
    stored, lines = stats._cache["catalog"]
    stats._cache["catalog"] = (stored - 2000, lines)  # the period has passed
    assert stats._run("catalog", None, None) == (["atlas_catalog_x 2"], 0.0) and refreshes("ok") == 2


def test_a_failed_refresh_is_not_cached_and_the_next_scrape_retries(monkeypatch):
    def behaviour(n):
        if n == 1:
            raise RuntimeError("database is locked")
        return ["atlas_catalog_x 1"]

    stats, calls = stats_with_cache(monkeypatch, behaviour)
    with pytest.raises(RuntimeError):
        stats._run("catalog", None, None)
    assert "catalog" not in stats._cache and refreshes("error") == 1  # failure recorded, nothing cached as zero
    assert stats._run("catalog", None, None)[0] == ["atlas_catalog_x 1"] and refreshes("ok") == 1 and len(calls) == 2


def test_a_scrape_during_a_refresh_is_served_the_previous_result_or_reports_unavailable(monkeypatch):
    stats, calls = stats_with_cache(monkeypatch, lambda n: ["atlas_catalog_x 9"])
    lock = stats._cache_locks["catalog"]
    assert lock.acquire(blocking=False)  # another scrape is refreshing
    try:
        with pytest.raises(RuntimeError):  # nothing to serve yet: unavailable, never an invented zero
            stats._run("catalog", None, None)
        stats._cache["catalog"] = (stats._cache.get("catalog", (0,))[0] - 5000, ["atlas_catalog_x 3"])
        lines, age = stats._run("catalog", None, None)
        assert lines == ["atlas_catalog_x 3"] and age > 1000 and calls == []  # stale but real, no second refresh
    finally:
        lock.release()


# ---- several workers and restarts -------------------------------------------------------------------------

def worker(directory, token, *, now, in_flight=0, requests=0, sent=0):
    stats = Stats()
    for _ in range(in_flight):
        stats.begin()
    for _ in range(requests):
        stats.observe("GET", "/game/{cid}", 200, 0.01, sent_bytes=sent // max(requests, 1), kind="html")
    metrics.write_snapshot(directory, stats.families(), token=token, now=now)


def total(families, name):
    return sum(v for _, v in families[name]["series"])


def test_workers_sum_counters_and_bytes_but_only_live_workers_count_in_flight(tmp_path):
    worker(tmp_path, "live-a", now=1000, in_flight=2, requests=4, sent=400)
    worker(tmp_path, "live-b", now=1000, in_flight=1, requests=6, sent=600)
    worker(tmp_path, "stopped", now=100, in_flight=7, requests=10, sent=1000)  # silent for 900 s
    merged = metrics.collect(tmp_path, now=1010)
    assert total(merged, "atlas_http_requests_in_flight") == 3  # the stopped worker's 7 are not running anywhere
    assert total(merged, "atlas_http_requests_total") == 20 and total(merged, "atlas_http_response_bytes_total") == 2000
    metrics.compact(tmp_path, now=1010)
    again = metrics.collect(tmp_path, now=1010)
    assert total(again, "atlas_http_requests_total") == 20 and total(again, "atlas_http_response_bytes_total") == 2000
    assert total(again, "atlas_http_requests_in_flight") == 3


def test_a_restarted_worker_starts_at_zero_in_flight_and_keeps_the_totals_monotonic(tmp_path):
    worker(tmp_path, "before-restart", now=100, in_flight=5, requests=10, sent=1000)  # killed mid-request
    restarted = Stats()
    assert restarted.in_flight == 0 and sum(restarted.counts.values()) == 0  # a new process counts from zero
    metrics.write_snapshot(tmp_path, restarted.families(), token="after-restart", now=1000)
    merged = metrics.collect(tmp_path, now=1010)
    assert total(merged, "atlas_http_requests_in_flight") == 0
    assert total(merged, "atlas_http_requests_total") == 10  # the old process's counts are still included
    lines = metrics.render(merged)
    assert "atlas_http_requests_in_flight 0" in lines

