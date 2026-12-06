"""The startup replay (C1.9) runs once per process, so one lock timeout at startup must not skip it for good.

CI run 47650702115 (attempt 1): the sync thread's `sync.startup_replay` hit `database is locked` (another writer held
SQLite's write lock past the 5 s `busy_timeout`), logged "startup replay failed", and was never tried again: the
`sync_replayed_for` marker stayed unwritten and a fixture waiting for it timed out."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time

import pytest
from sqlalchemy import exc as sa_exc

from atlas import main, sync
from atlas.models import NodeState

from .conftest import build_settings

LOCKED = sa_exc.OperationalError("INSERT ...", {}, sqlite3.OperationalError("database is locked"))


@pytest.fixture
def quick_retries(monkeypatch):
    monkeypatch.setattr(main, "_REPLAY_RETRY_WAITS", (0.05, 0.05, 0.05))


def marker_written(st) -> bool:
    with st.maker() as sess:
        row = sess.get(NodeState, "sync_replayed_for")
        return row is not None and row.value == sync.replay_marker()


def test_startup_replay_survives_a_write_lock_held_past_busy_timeout(tmp_path, monkeypatch, quick_retries):
    # Only the sync loop runs: the other loops would write to the same file while the lock is held and add noise.
    for name in ("_housekeeping", "_cache_media", "_mailer", "_group_loop", "_link_loop"):
        monkeypatch.setattr(main, name, lambda *args, **kwargs: None)
    attempts: list[str] = []
    real = sync.startup_replay

    def spy(maker, ctx):
        try:
            result = real(maker, ctx)
        except Exception as exc:
            attempts.append(f"failed: {exc}")
            raise
        attempts.append("ok")
        return result

    monkeypatch.setattr(sync, "startup_replay", spy)
    settings = build_settings(database_url=f"sqlite:///{tmp_path}/r.db", bootstrap_admin_token="b" * 40,
                              media_dir=str(tmp_path / "media"), media_cache_enabled=False,
                              public_url="http://localhost:8000")
    app = main.create_app(settings)
    st = app.state.atlas
    locked, release = threading.Event(), threading.Event()

    def hold_write_lock():  # another writer: longer than one busy_timeout (5 s)
        conn = sqlite3.connect(tmp_path / "r.db", isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        locked.set()
        release.wait(6.0)
        conn.execute("ROLLBACK")
        conn.close()

    holder = threading.Thread(target=hold_write_lock)
    holder.start()
    assert locked.wait(5)
    from fastapi.testclient import TestClient

    try:
        with TestClient(app):
            deadline = time.monotonic() + 25
            while not marker_written(st) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker_written(st), f"the startup replay never completed; attempts: {attempts}"
    finally:
        release.set()
        holder.join()
    assert attempts[-1] == "ok" and attempts.count("ok") == 1, attempts  # one successful replay, at the end
    assert attempts[:-1] and all("database is locked" in a for a in attempts[:-1]), attempts  # after >=1 lock timeout


def test_retries_are_bounded_and_the_final_failure_is_logged(monkeypatch, caplog, quick_retries):
    calls = []

    def locked(maker, ctx):
        calls.append(1)
        raise LOCKED

    monkeypatch.setattr(sync, "startup_replay", locked)
    with caplog.at_level(logging.INFO, logger="atlas"):
        main._startup_replay(None, None, threading.Event())
    assert len(calls) == 1 + len(main._REPLAY_RETRY_WAITS)
    [final] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert "startup replay failed after 4 attempts" in final.getMessage()
    assert "database is locked" in final.getMessage()


def test_an_error_that_is_not_contention_is_not_retried(monkeypatch, caplog, quick_retries):
    calls = []

    def broken(maker, ctx):
        calls.append(1)
        raise sa_exc.OperationalError("SELECT ...", {}, sqlite3.OperationalError("no such table: node_state"))

    monkeypatch.setattr(sync, "startup_replay", broken)
    with caplog.at_level(logging.WARNING, logger="atlas"):
        main._startup_replay(None, None, threading.Event())
    assert len(calls) == 1
    assert "startup replay failed: " in caplog.text and "no such table" in caplog.text


def test_a_stopping_app_does_not_keep_retrying(monkeypatch):
    monkeypatch.setattr(main, "_REPLAY_RETRY_WAITS", (30.0, 30.0))
    calls = []
    stop = threading.Event()

    def locked(maker, ctx):
        calls.append(1)
        stop.set()  # the app is shutting down while the replay waits for the lock
        raise LOCKED

    monkeypatch.setattr(sync, "startup_replay", locked)
    started = time.monotonic()
    main._startup_replay(None, None, stop)
    assert len(calls) == 1 and time.monotonic() - started < 5
