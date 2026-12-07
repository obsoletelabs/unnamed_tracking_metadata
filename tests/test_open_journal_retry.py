"""The upgrade journal is opened once per process, in `create_app`, so one lock timeout there must not lose it for good.

`open_journal` takes the database write lock (SQLite BEGIN IMMEDIATE, bounded by `busy_timeout`, or a PostgreSQL advisory
lock). When another worker or process holds it past the wait the open fails with `database is locked`; before this
change `create_app` only logged that, and `upgrade.step` returns None when there is no journal, so every upgrade step of
that process went unrecorded until the next restart (the same contention class as the startup replay, #164)."""

from __future__ import annotations

import logging
import sqlite3
import time

import pytest
from sqlalchemy import exc as sa_exc

from atlas import main, upgrade
from atlas.models import NodeState

from .conftest import build_settings

LOCKED = sa_exc.OperationalError("INSERT ...", {}, sqlite3.OperationalError("database is locked"))


@pytest.fixture
def quick_retries(monkeypatch):
    monkeypatch.setattr(main, "_JOURNAL_RETRY_WAITS", (0.01, 0.01, 0.01))


def make_app(tmp_path):
    settings = build_settings(database_url=f"sqlite:///{tmp_path}/j.db", bootstrap_admin_token="b" * 40,
                              media_dir=str(tmp_path / "media"), media_cache_enabled=False,
                              public_url="http://localhost:8000")
    return main.create_app(settings)


def journal_row(app) -> bool:
    with app.state.atlas.maker() as s:
        return s.get(NodeState, upgrade.KEY) is not None


def test_a_lock_timeout_while_opening_the_journal_is_retried(tmp_path, monkeypatch, quick_retries):
    real, calls = upgrade.open_journal, []

    def flaky(maker, ctx, engine=None):
        calls.append(1)
        if len(calls) <= 2:
            raise LOCKED
        return real(maker, ctx, engine)

    monkeypatch.setattr(upgrade, "open_journal", flaky)
    app = make_app(tmp_path)
    assert len(calls) == 3 and journal_row(app)  # the journal exists, so `step` has something to record into
    assert upgrade.step(app.state.atlas.maker, app.state.atlas.ctx) is not None


def test_the_retries_are_bounded_and_giving_up_is_logged_loudly(tmp_path, monkeypatch, caplog, quick_retries):
    calls = []

    def locked(maker, ctx, engine=None):
        calls.append(1)
        raise LOCKED

    monkeypatch.setattr(upgrade, "open_journal", locked)
    with caplog.at_level(logging.INFO, logger="atlas"):
        app = make_app(tmp_path)
    assert len(calls) == 1 + len(main._JOURNAL_RETRY_WAITS)
    [final] = [r for r in caplog.records if r.levelno == logging.ERROR and "upgrade journal" in r.getMessage()]
    assert "after 4 attempts" in final.getMessage() and "database is locked" in final.getMessage()
    assert "restart" in final.getMessage()  # says what the operator must do: nothing else will open it
    assert not journal_row(app)


def test_an_error_that_is_not_contention_is_not_retried(tmp_path, monkeypatch, caplog, quick_retries):
    calls = []

    def broken(maker, ctx, engine=None):
        calls.append(1)
        raise sa_exc.OperationalError("SELECT ...", {}, sqlite3.OperationalError("no such table: node_state"))

    monkeypatch.setattr(upgrade, "open_journal", broken)
    with caplog.at_level(logging.ERROR, logger="atlas"):
        make_app(tmp_path)
    assert len(calls) == 1
    assert "opening the upgrade journal failed" in caplog.text and "no such table" in caplog.text


def test_a_first_try_that_works_does_not_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_JOURNAL_RETRY_WAITS", (30.0, 30.0))
    started = time.monotonic()
    app = make_app(tmp_path)
    assert journal_row(app) and time.monotonic() - started < 25
