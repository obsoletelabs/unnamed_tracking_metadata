"""Statement count and instrumentation overhead of the database and search metrics (#74), on a catalogue workload.

    uv run python -m tools.bench_db_metrics [--records 2000] [--rounds 15] [--engine sqlite|postgres]

Seeds a throwaway catalogue (game records with release dates), then runs one fixed workload of catalogue reads
(title searches, release-date filters, browse pages, record details) with the metrics off and on, alternating the
two for `--rounds` rounds so drift hits both, and prints the statements per workload run and the wall-clock
median of each. Nothing here touches a real database: SQLite uses a temp directory, PostgreSQL a `pgserver` server
(or ATLAS_TEST_PG_URL, whose `public` schema is then dropped: point it at a scratch database).
"""

from __future__ import annotations

import argparse
import os
import statistics
import tempfile
import time

from sqlalchemy import event

from atlas import db, instruments, metrics, service
from atlas.metrics import REGISTRY
from atlas.service import Ctx
from atlas.signing import load_identity
from tests.conftest import batch, build_settings

WORDS = ("Quest", "Shadow", "Legend", "Crystal", "Harbor", "Garden", "Signal", "Ember", "Orbit", "Tundra")


def _url(kind: str) -> tuple[str, object | None]:
    if kind == "sqlite":
        return f"sqlite:///{tempfile.mkdtemp()}/bench.db", None
    url = os.environ.get("ATLAS_TEST_PG_URL")
    if url:
        return url, None
    import pgserver

    srv = pgserver.get_server(tempfile.mkdtemp())
    return srv.get_uri().replace("postgresql://", "postgresql+psycopg://", 1), srv


def seed(maker, ctx, records: int) -> None:
    for start in range(0, records, 200):
        items = [{"external_id": str(i), "title": f"{WORDS[i % 10]} of the {WORDS[(i // 10) % 10]} {i}",
                  "release_date": f"{1995 + i % 30}-{1 + i % 12:02d}-{1 + i % 28:02d}"}
                 for i in range(start, min(start + 200, records))]
        with maker() as s:
            service.ingest(s, ctx, batch("bench", items), curator=True)
            s.commit()


def workload(maker) -> int:
    """A fixed run of catalogue reads, each in its own session as a request would be. Returns how many records came back."""
    got = 0
    with maker() as s:
        ids: list[str] = []
        for q in ("quest", "shadow garden", "orbit", "ember tundra", "zzzz nothing", "legend of"):
            rows = service.search(s, q, limit=25)
            ids += [r.id for r in rows[:2]]
            got += len(rows)
    for i, (low, high) in enumerate((("1995", "1999"), ("2005", "2010"), ("2020", None), (None, "2000"))):
        with maker() as s:
            got += len(service.search(s, "", released_from=low, released_to=high, limit=25, offset=i * 25))
    for page in range(4):
        with maker() as s:
            got += len(service.search(s, "", limit=25, offset=page * 25, sort="title"))
    for cid in ids * 2:
        with maker() as s:
            service.get_canonical(s, cid)
            got += 1
    for q in ("quest", "crystal harbor", "signal"):
        for off in (0, 25):
            with maker() as s:
                got += len(service.search(s, q, limit=25, offset=off))
    return got


def timed(maker) -> float:
    start = time.perf_counter()
    workload(maker)
    return time.perf_counter() - start


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--records", type=int, default=2000)
    ap.add_argument("--rounds", type=int, default=15)
    ap.add_argument("--engine", choices=("sqlite", "postgres"), default="sqlite")
    args = ap.parse_args()
    url, server = _url(args.engine)
    plain = db.make_engine(url)
    if args.engine == "postgres":
        with plain.begin() as c:
            c.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    db.upgrade(url)
    maker = db.make_sessionmaker(plain)
    with maker() as s:
        ctx = Ctx(build_settings(database_url=url), load_identity(s))
        s.commit()
    seed(maker, ctx, args.records)

    statements = [0]
    event.listen(plain, "before_cursor_execute", lambda *a: statements.__setitem__(0, statements[0] + 1))
    metrics.enable(False)
    workload(maker)  # warm the caches and the pool once
    statements[0] = 0
    workload(maker)
    per_run = statements[0]

    off, on = [], []
    db.instrument(plain)  # the listeners stay attached; they record only while metrics are enabled
    for i in range(args.rounds):
        for state in ((False, True) if i % 2 == 0 else (True, False)):  # alternate who goes first
            metrics.enable(state)
            (on if state else off).append(timed(maker))
    metrics.enable(True)
    observed = sum(v[2] for _, v in instruments.db_query.snapshot()["series"])
    waits = sum(v[2] for _, v in instruments.db_connection_wait.snapshot()["series"])
    REGISTRY.reset()
    m_off, m_on = statistics.median(off), statistics.median(on)
    print(f"engine={args.engine} records={args.records} rounds={args.rounds}")
    print(f"statements per workload run: {per_run}")
    print(f"median workload time, metrics off: {m_off * 1000:.1f} ms; on: {m_on * 1000:.1f} ms")
    print(f"overhead: {(m_on - m_off) * 1000:+.2f} ms per run = {(m_on - m_off) / m_off * 100:+.1f}%, "
          f"{(m_on - m_off) / per_run * 1e6:+.1f} us per statement")
    print(f"min off {min(off) * 1000:.1f} ms / min on {min(on) * 1000:.1f} ms; "
          f"statements timed while on: {observed}; pool acquisitions timed: {waits}")
    plain.dispose()
    if server is not None:
        server.cleanup()


if __name__ == "__main__":
    main()
