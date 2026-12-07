"""Media and image-cache metrics (#73): what the cache records on bad images, bad origins, bursts, full disks, uploads
and deletes, and what it leaves out.

`test_metrics_instrumentation.py` has the wrapper-level test and the first request-counter test. This file runs the real
download path (`media.cache_pending` over an in-process transport, the SSRF guard's resolver faked) and the real routes
and adds the rest of the issue's contract: every failure class, bytes counted where they are received (decoded, and
also for a download that then fails), no conditional or repeated fetch, a burst of downloads of one image, disk-write
failure, uploads (transform and store), deletes, served bytes, storage gauges that are unknown rather than zero,
disabled metrics, a restart and the label enums. Every image is generated here.
"""

from __future__ import annotations

import gzip
import io
import re
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select

from atlas import facets, instruments, main, media, metrics, service
from atlas.main import _cache_media as cache_worker  # the loop itself: the autouse fixture replaces it on `main`
from atlas.metrics import REGISTRY
from atlas.models import Artwork

from .conftest import batch, build_settings
from .test_media_facets import client_for, png, resolver  # noqa: F401  (resolver is a fixture)
from .test_media_quality import arts, image, seed
from .test_media_worker import StopAfterWaits
from .test_metrics_instrumentation import (  # noqa: F401  (autouse fixtures: recorder on, background loops off)
    count,
    no_background_writers,
    recording,
    scrape,
    series,
)
from .test_web import signup, token

PNG_HEADERS = {"content-type": "image/png"}
ADMIN_TOKEN = "b" * 40


@pytest.fixture
def site(tmp_path):
    """The web site on SQLite with one game, like `test_web.site` but without waiting for the startup replay (the
    background loops are off here, see `no_background_writers`)."""
    settings = build_settings(database_url=f"sqlite:///{tmp_path}/w.db", bootstrap_admin_token=ADMIN_TOKEN,
                              media_dir=str(tmp_path / "media"), media_cache_enabled=False,
                              public_url="http://localhost:8000", metrics_enabled=True, metrics_cache_seconds=0)
    app = main.create_app(settings)
    st = app.state.atlas
    with st.maker() as sess:
        [r] = service.ingest(sess, st.ctx, batch("igdb", [{"external_id": "1", "title": "Hades"}]), system=True)
        sess.commit()
    with TestClient(app, base_url="http://localhost:8000", follow_redirects=False) as c:
        c.gid, c.st, c.st_app = r.canonical_id, st, app
        yield c


def ops() -> dict[tuple[str, str, str], float]:
    return {tuple(k): v for k, v in series(instruments.media_operations).items()}


def scrape_lines(app, prefix: str) -> list[str]:
    return [line for line in scrape(app).splitlines() if line.startswith(prefix)]


def queue(session, ctx, urls, tmp_path, **settings):
    """Artwork rows of the `steam` source (a provider: its images are downloaded) and the settings to cache them."""
    cid = seed(session, ctx)
    facets.set_artwork(session, ctx, cid, "steam", [{"kind": "screenshot", "url": url} for url in urls])
    session.commit()
    return cid, ctx.settings.model_copy(update={"media_dir": str(tmp_path / "media"), **settings})


# ---- download outcomes and bytes -----------------------------------------------------------------------------

def test_every_download_failure_class_has_one_outcome_and_the_bytes_that_crossed_the_wire(
        session, ctx, resolver, tmp_path, maker):  # noqa: F811
    good, bmp = image(64, 36), io.BytesIO()
    Image.new("RGB", (8, 8)).save(bmp, "BMP")
    garbage, oversized = b"not an image " * 40, b"\x89PNG" + b"0" * 4000
    answers = {
        "/ok.png": httpx.Response(200, content=good, headers=PNG_HEADERS),
        "/gone.png": httpx.Response(404, content=b"x" * 50, headers=PNG_HEADERS),
        "/down.png": httpx.Response(503, content=b"x" * 50, headers=PNG_HEADERS),
        "/page.png": httpx.Response(200, content=b"<html>" * 20, headers={"content-type": "text/html"}),
        "/bmp.png": httpx.Response(200, content=bmp.getvalue(), headers=PNG_HEADERS),  # decodes, but not a format
        "/garbage.png": httpx.Response(200, content=garbage, headers=PNG_HEADERS),
        "/declared.png": httpx.Response(200, content=b"x", headers={**PNG_HEADERS, "content-length": "999999"}),
        # no Content-Length (chunked): the cap is hit while reading, after three 1 KiB chunks of a 2 KiB limit
        "/stream.png": httpx.Response(200, content=(oversized[i:i + 1024] for i in range(0, len(oversized), 1024)),
                                      headers=PNG_HEADERS),
    }
    cid, s = queue(session, ctx, [f"https://img.test{path}" for path in answers], tmp_path, media_max_bytes=2048)
    assert media.cache_pending(maker, s, client_for(lambda r: answers[r.url.path])) == 1

    assert ops() == {("artwork", "fetch", "ok"): 1, ("artwork", "store", "ok"): 1,
                     ("artwork", "fetch", "status_404"): 1, ("artwork", "fetch", "status_5xx"): 1,
                     ("artwork", "fetch", "bad_type"): 2, ("artwork", "fetch", "bad_image"): 1,
                     ("artwork", "fetch", "too_large"): 2}
    # bytes are counted as received: nothing for an error status, a refused content type or a declared length (the body
    # is never read), what was read for a stream stopped at the cap, and the whole body that then fails to decode
    assert count(instruments.media_bytes, source="origin") == len(good) + len(bmp.getvalue()) + len(garbage) + 3 * 1024
    assert count(instruments.media_duration, kind="artwork", operation="fetch") == 8  # every fetch is timed
    stored = arts(session, cid)
    assert sorted(a.last_error or "ok" for a in stored.values()) == sorted(
        ["ok", "status_404", "status_5xx", "bad_type", "bad_type", "bad_image", "too_large", "too_large"])
    assert all("img.test" not in v for key in series(instruments.media_operations) for v in key)  # no URL in a label


def test_a_compressed_body_counts_decoded_bytes_not_wire_bytes(session, ctx, resolver, tmp_path, maker):  # noqa: F811
    plain = image(256, 256)
    wire = gzip.compress(plain)
    assert len(wire) != len(plain)
    cid, s = queue(session, ctx, ["https://img.test/z.png"], tmp_path)
    handler = lambda r: httpx.Response(200, content=wire, headers={**PNG_HEADERS, "content-encoding": "gzip"})  # noqa: E731
    assert media.cache_pending(maker, s, client_for(handler)) == 1
    assert count(instruments.media_bytes, source="origin") == len(plain)  # content-decoded (what a bomb is capped on)
    assert arts(session, cid)["https://img.test/z.png"].size_bytes == len(plain)


def test_no_conditional_request_is_made_and_a_cached_image_is_not_fetched_again(
        session, ctx, resolver, tmp_path, maker):  # noqa: F811
    seen: list[httpx.Request] = []

    def origin(request):
        seen.append(request)
        return httpx.Response(200, content=image(64, 36), headers={**PNG_HEADERS, "etag": '"v1"',
                                                                  "last-modified": "Wed, 01 Jan 2025 00:00:00 GMT"})

    cid, s = queue(session, ctx, ["https://img.test/a.png"], tmp_path)
    assert media.cache_pending(maker, s, client_for(origin)) == 1
    assert media.cache_pending(maker, s, client_for(origin)) == 0  # a second pass finds nothing to do
    assert len(seen) == 1
    sent = {name.lower() for name in seen[0].headers}
    assert not sent & {"if-none-match", "if-modified-since", "range"}  # nothing to revalidate: no 304 exists here
    assert ops() == {("artwork", "fetch", "ok"): 1, ("artwork", "store", "ok"): 1}


def test_an_origin_that_answers_304_anyway_is_a_client_error_with_no_bytes(session, ctx, resolver, tmp_path, maker):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png"], tmp_path)
    media.cache_pending(maker, s, client_for(lambda r: httpx.Response(304)))
    assert ops() == {("artwork", "fetch", "status_4xx"): 1} and series(instruments.media_bytes) == {}
    assert arts(session, cid)["https://img.test/a.png"].blob_hash is None  # still uncached, retried with back-off


def test_unreachable_origins_and_the_per_host_limit(session, ctx, resolver, tmp_path, maker):  # noqa: F811
    def origin(request):
        if request.url.path == "/slow.png":
            raise httpx.ConnectTimeout("slow")
        if request.url.path == "/refused.png":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, content=image(64, 36), headers=PNG_HEADERS)

    cid, s = queue(session, ctx, [f"https://img.test/{n}.png" for n in ("slow", "refused", "a", "b", "c")], tmp_path,
                   media_host_rpm=4)  # a fifth request to one host inside a minute is held back, not failed
    media.cache_pending(maker, s, client_for(origin))
    assert ops() == {("artwork", "fetch", "timeout"): 1, ("artwork", "fetch", "dns_failed"): 1,
                     ("artwork", "fetch", "ok"): 2, ("artwork", "store", "ok"): 2, ("artwork", "fetch", "deferred"): 1}
    held = [a for a in arts(session, cid).values() if a.last_error == "timeout" and a.fail_count == 0]
    assert len(held) == 1  # deferred is this node's own limit: no back-off, not counted as a failure of the image


def test_a_burst_of_downloads_of_one_image_is_bounded_per_host_and_counted_exactly(resolver, tmp_path):  # noqa: F811
    """Several workers (or one slow request path) asking for the same image at once: the per-host limit bounds the
    concurrent downloads and every one is counted once, so a stampede is visible as a rate, not hidden."""
    data = image(128, 72)
    live = peak = 0
    lock = threading.Lock()

    def origin(request):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.05)
        with lock:
            live -= 1
        return httpx.Response(200, content=data, headers=PNG_HEADERS)

    s = build_settings(media_dir=str(tmp_path / "media"), media_host_concurrency=2, media_host_rpm=100)
    client = client_for(origin)
    errors: list[BaseException] = []

    def one():
        try:
            media._fetch_measured("artwork", lambda: media._request(client, "https://img.test/hot.png", s), s)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=one) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and peak <= 2
    assert ops() == {("artwork", "fetch", "ok"): 8}
    assert count(instruments.media_bytes, source="origin") == 8 * len(data)


# ---- peers and the group, interrupts -------------------------------------------------------------------------

def test_peer_and_group_bytes_are_counted_by_source_even_when_the_answer_is_refused(resolver, tmp_path):  # noqa: F811
    import hashlib

    s = build_settings(media_dir=str(tmp_path / "media"))
    data = image(64, 36)
    digest = hashlib.sha256(data).hexdigest()
    ok = client_for(lambda r: httpx.Response(200, content=data, headers=PNG_HEADERS))
    assert media._peer_request(ok, "http://peer.test", digest, None, s) == data
    wrong = client_for(lambda r: httpx.Response(200, content=b"someone else's bytes", headers=PNG_HEADERS))
    with pytest.raises(media.MediaError) as exc:
        media._peer_request(wrong, "http://peer.test", digest, None, s)
    assert exc.value.code == "bad_image"  # bytes that do not hash to the digest
    missing = client_for(lambda r: httpx.Response(404))
    with pytest.raises(media.MediaError):
        media._peer_request(missing, "http://peer.test", digest, None, s)
    assert count(instruments.media_bytes, source="peer") == len(data) + len(b"someone else's bytes")

    art = Artwork(canonical_id="atlas:x", source="steam", kind="screenshot", url="https://img.test/g.png")
    assert media._from_group(None, s, art, lambda session, row: data) == data
    assert count(instruments.media_bytes, source="group") == len(data)
    assert media._from_group(None, s, art, lambda session, row: None) is None  # nothing received, nothing counted
    assert count(instruments.media_bytes, source="group") == len(data)


class Interrupt(BaseException):
    """What `KeyboardInterrupt`, `SystemExit` and an asyncio cancellation have in common: not an `Exception`."""


def test_an_interrupt_is_cancelled_and_an_unexpected_error_is_error_never_ok(tmp_path, monkeypatch):
    s = build_settings(media_dir=str(tmp_path / "media"))

    def interrupted():
        raise Interrupt

    def broken():
        raise RuntimeError("secret detail at https://img.test/x.png")

    with pytest.raises(Interrupt):
        media._fetch_measured("artwork", interrupted, s)
    with pytest.raises(RuntimeError):
        media._fetch_measured("artwork", broken, s)
    monkeypatch.setattr(media, "reencode_upload", lambda *a: (_ for _ in ()).throw(Interrupt()))
    with pytest.raises(Interrupt):
        media.reencode_measured("artwork", b"x", s)
    assert ops() == {("artwork", "fetch", "cancelled"): 1, ("artwork", "fetch", "error"): 1,
                     ("artwork", "transform", "cancelled"): 1}
    assert all("secret" not in v for key in series(instruments.media_operations) for v in key)


def test_a_store_interrupted_or_failing_unexpectedly_is_not_a_storage_error(tmp_path, monkeypatch):
    s = build_settings(media_dir=str(tmp_path / "media"))
    monkeypatch.setattr(media, "store", lambda *a: (_ for _ in ()).throw(Interrupt()))
    with pytest.raises(Interrupt):
        media._store_measured("artwork", s, b"x", "png")
    monkeypatch.setattr(media, "store", lambda *a: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        media._store_measured("artwork", s, b"x", "png")
    assert ops() == {("artwork", "store", "cancelled"): 1, ("artwork", "store", "error"): 1}


# ---- the disk ------------------------------------------------------------------------------------------------

def test_a_disk_write_failure_is_a_store_error_and_leaves_the_image_to_be_retried(
        session, ctx, resolver, tmp_path, maker):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png"], tmp_path)
    (tmp_path / "media").write_text("a file where the directory should be")
    with pytest.raises(media.MediaStorageError):
        media.cache_pending(maker, s, client_for(lambda r: httpx.Response(200, content=image(64, 36),
                                                                         headers=PNG_HEADERS)))
    assert ops() == {("artwork", "fetch", "ok"): 1, ("artwork", "store", "storage_error"): 1}
    art = arts(session, cid)["https://img.test/a.png"]
    assert (art.blob_hash, art.fail_count, art.last_error) == (None, 0, None)  # the image is not at fault: no back-off
    assert count(instruments.media_duration, kind="artwork", operation="store") == 1


def test_the_cache_worker_records_a_full_disk_as_a_failed_background_run_and_keeps_running(
        session, ctx, resolver, tmp_path, maker, monkeypatch):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png"], tmp_path)
    (tmp_path / "media").write_text("not a directory")
    ctx.settings = s
    stop = StopAfterWaits(2)
    real = media.cache_pending
    origin = client_for(lambda r: httpx.Response(200, content=image(64, 36), headers=PNG_HEADERS))
    monkeypatch.setattr(media, "cache_pending", lambda m, st, client=None, group_fetch=None: real(m, st, origin,
                                                                                                    group_fetch))
    cache_worker(maker, ctx, stop)
    assert len(stop.waits) == 2  # the loop survived both failures
    assert count(instruments.background_ops, operation="media_cache", outcome="error") == 2
    assert ops()[("artwork", "store", "storage_error")] == 2


# ---- uploads and deletes -------------------------------------------------------------------------------------

def test_an_upload_is_one_transform_and_one_store_and_a_bad_one_is_counted_by_reason(site):  # noqa: F811
    signup(site, "alice")  # the first account administers: the upload applies at once
    t = token(site, f"/game/{site.gid}")
    path = f"/game/{site.gid}/artwork/upload"
    ok = site.post(path, data={"csrf": t, "kind": "key_art"}, files={"file": ("c.png", png(30, 40), "image/png")})
    html = site.post(path, data={"csrf": t, "kind": "key_art"}, files={"file": ("x.png", b"<html>no</html>", "image/png")})
    svg = site.post(path, data={"csrf": t, "kind": "key_art"},
                    files={"file": ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
                                    "image/svg+xml")})
    assert (ok.status_code, html.status_code, svg.status_code) == (303, 400, 400)
    assert ops() == {("artwork", "transform", "ok"): 1, ("artwork", "store", "ok"): 1,
                     ("artwork", "transform", "bad_image"): 2}  # an SVG is not a format either: it does not decode
    assert count(instruments.media_duration, kind="artwork", operation="transform") == 3
    # an upload moves no download counter: nothing came from an origin, a peer or the group
    assert series(instruments.media_bytes) == {}


def test_the_logo_and_an_achievement_icon_are_their_own_kinds(tmp_path):
    s = build_settings(media_dir=str(tmp_path / "media"))
    data, ext, *_ = media.reencode_measured("site_logo", png(40, 40), s)
    media.store_measured("site_logo", s, data, ext)
    data, ext, *_ = media.reencode_measured("achievement_icon", png(16, 16), s)
    media.store_measured("achievement_icon", s, data, ext)
    with pytest.raises(media.MediaError):
        media.reencode_measured("achievement_icon", b"nope", s)
    assert ops() == {("site_logo", "transform", "ok"): 1, ("site_logo", "store", "ok"): 1,
                     ("achievement_icon", "transform", "ok"): 1, ("achievement_icon", "store", "ok"): 1,
                     ("achievement_icon", "transform", "bad_image"): 1}


def test_clearing_the_cache_counts_each_file_deleted_and_each_image_forgotten(
        session, ctx, resolver, tmp_path, maker):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png", "https://img.test/b.png", "https://img.test/c.png"],
                   tmp_path)
    same = image(64, 36)  # two of the three rows hold the same bytes: one file
    other = image(80, 45)
    media.cache_pending(maker, s, client_for(lambda r: httpx.Response(
        200, content=other if r.url.path == "/c.png" else same, headers=PNG_HEADERS)))
    session.expire_all()
    REGISTRY.reset()
    assert media.clear_cache(session, s) == 3
    session.commit()
    assert ops() == {("artwork", "delete", "ok"): 2}  # two files for three rows
    assert count(instruments.media_evictions, reason="manual") == 3
    assert not [p for p in (tmp_path / "media").rglob("*") if p.is_file()]
    assert all(a.blob_hash is None for a in session.scalars(select(Artwork)))


def test_a_file_that_cannot_be_deleted_is_a_storage_error_and_still_raises(tmp_path, monkeypatch):
    path = tmp_path / "x.png"
    path.write_bytes(b"x")

    def refuse(self, missing_ok=False):
        raise PermissionError("read-only volume")

    monkeypatch.setattr(type(path), "unlink", refuse)
    with pytest.raises(PermissionError):
        media.delete_measured("artwork", path)
    assert ops() == {("artwork", "delete", "storage_error"): 1}


# ---- serving -------------------------------------------------------------------------------------------------

def test_serving_counts_hits_misses_refusals_and_redirects_by_route_and_the_bytes_sent(site, resolver):  # noqa: F811
    signup(site, "alice")
    t = token(site, f"/game/{site.gid}")
    site.post(f"/game/{site.gid}/artwork/upload", data={"csrf": t, "kind": "key_art"},
              files={"file": ("c.png", png(30, 40), "image/png")})
    with site.st.maker() as s:
        art = s.scalars(select(Artwork).where(Artwork.canonical_id == site.gid)).one()
        art_id, digest, stored = art.id, art.blob_hash, art.size_bytes
        facets.set_artwork(s, site.st.ctx, site.gid, "steam", [{"kind": "hero", "url": "https://img.test/h.png"}])
        s.commit()
        remote = s.scalars(select(Artwork).where(Artwork.source == "steam")).one().id
    api = {"Authorization": "Bearer " + ADMIN_TOKEN}
    REGISTRY.reset()
    assert site.get(f"/media/{digest}").status_code == 200  # the site route, a cached upload
    assert site.get(f"/api/v2/artwork/{art_id}/image", headers=api).status_code == 200
    conditional = site.get(f"/api/v2/artwork/{art_id}/image", headers={**api, "If-None-Match": f'"{digest}"'})
    assert conditional.status_code == 200 and len(conditional.content) == stored  # no 304: the full file, every time
    assert site.get("/media/" + "0" * 64).status_code == 404  # unknown digest
    assert site.get(f"/api/v2/artwork/{remote}/image", headers=api).status_code == 404  # steam row, host not allowed
    assert site.get(f"/api/v2/artwork/{art_id}/image", headers=api).status_code == 200
    # the provider's cached bytes stop being served when the node's policy says `none`
    site.st.base = site.st.base.model_copy(update={"media_policy": {"steam": {"fetch": "none"}}})
    site.st.ctx.settings = site.st.ctx.settings.model_copy(update={"media_policy": {"steam": {"fetch": "none"}}})
    assert site.get(f"/api/v2/artwork/{remote}/image", headers=api).status_code == 404
    got = series(instruments.media_cache)
    assert got[("media", "hit")] == 1 and got[("media", "miss")] == 1
    assert got[("image", "hit")] == 3 and got[("image", "refused")] == 2
    assert "/api/v2/artwork" not in str(REGISTRY.snapshot()) and digest not in str(REGISTRY.snapshot())

    body = scrape(site.st_app)
    served = re.search(r'atlas_http_response_bytes_total\{route="/media/\{digest\}",kind="image"\} (\d+)', body)
    assert served and int(served.group(1)) == stored  # served bytes live in the HTTP family, as measured by the server
    assert re.search(r'atlas_http_response_bytes_total\{route="[^"]*image[^"]*",kind="image"\} (\d+)', body)


# ---- storage gauges ------------------------------------------------------------------------------------------

def test_storage_gauges_distinguish_unknown_from_zero_and_rows_do_not_depend_on_the_directory(tmp_path, monkeypatch):
    app = main.create_app(build_settings(database_url=f"sqlite:///{tmp_path}/t.db", media_dir=str(tmp_path / "media"),
                                         media_cache_enabled=False, metrics_enabled=True, metrics_cache_seconds=0))
    present = scrape(app)
    assert "atlas_media_storage_present 1" in present and "atlas_media_storage_bytes 0" in present  # empty, known
    free = int(re.search(r'atlas_media_filesystem_bytes\{state="free"\} (\d+)', present).group(1))
    total = int(re.search(r'atlas_media_filesystem_bytes\{state="total"\} (\d+)', present).group(1))
    assert 0 < free <= total

    import shutil

    monkeypatch.setattr(shutil, "disk_usage", lambda path: (_ for _ in ()).throw(OSError("no such device")))
    unknown = scrape(app)
    assert "atlas_media_storage_bytes 0" in unknown and "atlas_media_filesystem_bytes" not in unknown  # unknown

    monkeypatch.undo()
    # a directory that is not there and cannot be made (the readiness probe creates a missing one when it can)
    (tmp_path / "afile").write_text("x")
    nowhere = str(tmp_path / "afile" / "media")
    st = app.state.atlas
    st.base = st.base.model_copy(update={"media_dir": nowhere})
    st.ctx.settings = st.ctx.settings.model_copy(update={"media_dir": nowhere})
    gone = scrape(app)
    assert "atlas_media_storage_present 0" in gone
    assert "atlas_media_storage_bytes" not in gone and "atlas_media_filesystem_bytes" not in gone
    assert 'atlas_media_artwork{state="total"} 0' in gone  # the artwork rows come from the database


def test_failing_artwork_and_the_scan_limit_show_in_the_collector(session, ctx, resolver, tmp_path, maker):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png", "https://img.test/b.png"], tmp_path)
    media.cache_pending(maker, s, client_for(lambda r: httpx.Response(
        200, content=image(64, 36), headers=PNG_HEADERS) if r.url.path == "/a.png" else httpx.Response(404)))
    assert media.stats(session) == {"total": 2, "cached": 1, "failing": 1}
    assert media.storage_usage(s)["files"] == 1 and media.storage_usage(s, limit=0)["truncated"] is True
    assert media.filesystem_usage(s)["total"] > 0
    assert media.filesystem_usage(build_settings(media_dir=str(tmp_path / "absent"))) is None


# ---- disabled, restart, labels -------------------------------------------------------------------------------

def test_disabled_metrics_record_nothing_and_do_not_change_what_the_cache_does(
        session, ctx, resolver, tmp_path, maker):  # noqa: F811
    cid, s = queue(session, ctx, ["https://img.test/a.png", "https://img.test/gone.png"], tmp_path)
    metrics.enable(False)
    try:
        REGISTRY.reset()
        done = media.cache_pending(maker, s, client_for(lambda r: httpx.Response(
            200, content=image(64, 36), headers=PNG_HEADERS) if r.url.path == "/a.png" else httpx.Response(404)))
    finally:
        metrics.enable(True)
    assert done == 1 and media.stats(session) == {"total": 2, "cached": 1, "failing": 1}
    assert all(not series(f) for f in (instruments.media_operations, instruments.media_duration,
                                       instruments.media_bytes, instruments.media_cache, instruments.media_evictions))


def test_a_restart_forgets_the_counters_but_not_the_cached_files(session, ctx, resolver, tmp_path, maker):  # noqa: F811
    seen = []

    def origin(request):
        seen.append(request.url.path)
        return httpx.Response(200, content=image(64, 36), headers=PNG_HEADERS)

    cid, s = queue(session, ctx, ["https://img.test/a.png"], tmp_path)
    media.cache_pending(maker, s, client_for(origin))
    assert count(instruments.media_bytes, source="origin") > 0
    REGISTRY.reset()  # the process restarts: rate() and increase() treat the drop as a reset
    assert series(instruments.media_operations) == {} and series(instruments.media_bytes) == {}
    assert media.cache_pending(maker, s, client_for(origin)) == 0 and seen == ["/a.png"]  # nothing is fetched again
    assert media.storage_usage(s)["files"] == 1  # the cache itself survived


def test_media_labels_are_the_documented_enums_and_hostile_values_fold():
    ops_family, bytes_family = instruments.media_operations, instruments.media_bytes
    assert ops_family.labels["operation"] == ("fetch", "store", "transform", "delete")
    assert ops_family.labels["kind"] == ("artwork", "achievement_icon", "site_logo")
    assert {"ok", "deferred", "storage_error", "error", "cancelled", "bad_image", "too_large"} <= set(
        ops_family.labels["outcome"])
    assert instruments.media_duration.labels["operation"] == ("fetch", "store", "transform")  # a delete is not timed
    assert bytes_family.labels == {"source": ("origin", "peer", "group")}
    ops_family.inc(kind="https://evil.example/x.png", operation="/etc/passwd", outcome="user@example.com")
    assert series(ops_family) == {(metrics.OTHER, metrics.OTHER, metrics.OTHER): 1}


def test_an_upload_to_a_full_or_unwritable_disk_is_counted_as_a_store_error(site):
    signup(site, "alice")
    t = token(site, f"/game/{site.gid}")
    unwritable = str(site.st.base.media_dir) + "-file"
    open(unwritable, "w").close()
    site.st.base = site.st.base.model_copy(update={"media_dir": unwritable})
    site.st.ctx.settings = site.st.ctx.settings.model_copy(update={"media_dir": unwritable})
    r = site.post(f"/game/{site.gid}/artwork/upload", data={"csrf": t, "kind": "key_art"},
                  files={"file": ("c.png", png(30, 40), "image/png")})
    assert r.status_code == 503  # the page says the node cannot store images; it was a 500 before
    assert ops() == {("artwork", "transform", "ok"): 1, ("artwork", "store", "storage_error"): 1}
    with site.st.maker() as s:
        assert s.scalars(select(Artwork).where(Artwork.canonical_id == site.gid)).first() is None


def test_a_logo_upload_to_an_unwritable_media_dir_is_a_503_and_a_store_error(site):  # noqa: F811
    signup(site, "alice")  # the first account administers
    t = token(site, "/admin/settings")
    unwritable = str(site.st.base.media_dir) + "-file"
    open(unwritable, "w").close()
    site.st.base = site.st.base.model_copy(update={"media_dir": unwritable})
    site.st.ctx.settings = site.st.ctx.settings.model_copy(update={"media_dir": unwritable})
    r = site.post("/admin/branding/logo", data={"csrf": t}, files={"file": ("logo.png", png(30, 40), "image/png")})
    assert r.status_code == 503  # the node cannot store images; it was a 500 before
    assert ops() == {("site_logo", "transform", "ok"): 1, ("site_logo", "store", "storage_error"): 1}
    assert "/media/" not in site.get("/").text.split('<main id="main" tabindex="-1">')[0]  # no logo was set
