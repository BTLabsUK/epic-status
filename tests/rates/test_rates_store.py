"""The collector's store: migrations both ways, series buckets, retention."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from epic_status.rates import store

DAY = 86400


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return store.connect(tmp_path / "rates.db")


def tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_migrate_up_and_down(conn: sqlite3.Connection) -> None:
    assert store.version(conn) == len(store.UP)
    assert {"kv", "observations", "epic_runs", "majors", "series", "fx_daily"} <= tables(conn)
    assert store.migrate(conn, 0) == 0
    assert tables(conn) == set()
    assert store.migrate(conn) == len(store.UP)
    with pytest.raises(ValueError):
        store.migrate(conn, len(store.UP) + 1)


def test_newer_schema_refused(conn: sqlite3.Connection) -> None:
    conn.execute(f"PRAGMA user_version = {len(store.UP) + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        store.migrate(conn)


def test_kv(conn: sqlite3.Connection) -> None:
    assert store.get(conn, "x") is None
    store.put(conn, "x", {"a": [1, 2]})
    store.put(conn, "x", {"a": [3]})
    assert store.get(conn, "x") == {"a": [3]}


def test_set_point_buckets_keep_the_close(conn: sqlite3.Connection) -> None:
    t = 1_796_000_000
    store.set_point(conn, "epic", t, 1.0)
    store.set_point(conn, "epic", t + 60, 1.1)
    five = store.series(conn, store.RES_5M, "epic", 0)
    assert list(five.values())[-1] == 1.1
    assert store.series(conn, store.RES_1D, "epic", 0) == {t - t % DAY: 1.1}
    store.set_point_if_absent(conn, store.RES_1D, "epic", t, 9.9)
    assert store.series(conn, store.RES_1D, "epic", 0) == {t - t % DAY: 1.1}
    store.set_point_if_absent(conn, store.RES_1D, "epic", t - DAY, 0.9)
    assert store.first_ts(conn, store.RES_1D, "epic") == t - DAY - (t - DAY) % DAY


def test_fx_overwrite_rules(conn: sqlite3.Connection) -> None:
    store.set_fx(conn, [(date(2026, 12, 1), "EUR", 0.9, "frankfurter")])
    store.set_fx(conn, [(date(2026, 12, 1), "EUR", 0.8, "ecb")], overwrite=False)
    assert store.fx_history(conn, "EUR") == [("2026-12-01", 0.9)]
    store.set_fx(conn, [(date(2026, 12, 1), "EUR", 0.95, "ecb")])
    assert store.fx_history(conn, "EUR") == [("2026-12-01", 0.95)]


def test_retention(conn: sqlite3.Connection) -> None:
    now = 1_796_000_000
    old, recent = now - 31 * DAY, now - 29 * DAY
    for ts in (old, recent):
        store.add_observations(conn, ts, [("nonkyc", "m", 1.0, True, None, None)])
        store.add_run(conn, ts, 1.0, 1.0, "ok", 2, 1000.0, 0.01)
        store.add_majors(conn, ts, {"BTC": (1.0, 3)})
    store.set_point(conn, "epic", now - 400 * DAY, 1.0)   # all three resolutions
    store.set_point(conn, "epic", now - 40 * DAY, 1.0)
    store.set_fx(conn, [(date(2020, 1, 1), "EUR", 0.9, "ecb")])
    gone = store.prune(conn, now)
    assert gone["observations"] == gone["epic_runs"] == gone["majors"] == 1
    assert gone[f"series_{store.RES_5M}"] == 2 and gone[f"series_{store.RES_1H}"] == 1
    assert len(store.series(conn, store.RES_1D, "epic", 0)) == 2     # daily kept for good
    assert len(store.series(conn, store.RES_1H, "epic", 0)) == 1
    assert store.fx_history(conn, "EUR")                               # FX kept for good
    assert conn.execute("SELECT COUNT(*) FROM epic_runs").fetchone()[0] == 1


def test_run_near(conn: sqlite3.Connection) -> None:
    store.add_run(conn, 1000, 1.0, 1.0, "ok", 2, 0.0, None)
    store.add_run(conn, 2000, 2.0, 2.0, "ok", 2, 0.0, None)
    store.add_run(conn, 2100, None, None, "stale", 0, 0.0, None)
    assert store.run_near(conn, 1900, 500) == 2.0
    assert store.run_near(conn, 5000, 500) is None
