"""The collector's SQLite store: what each run saw, the series the history files are
built from, and the state carried between runs (the collector is a oneshot).

Migrations are numbered and applied in order inside one transaction each; `PRAGMA
user_version` holds the number applied. Every migration has its reverse in `DOWN`, so
`migrate(conn, target)` can go back (`rates migrate --to N`).

Retention: raw observations and per-run EPIC/USD 30 days, majors per run 30 days, the
5-minute series 30 days, the hourly series one year; the daily series and FX per
currency per day are kept for good.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

UP: list[str] = [
    # 1: the first schema.
    """
    CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE observations (
        ts INTEGER NOT NULL, source TEXT NOT NULL, subject TEXT NOT NULL,
        value REAL, accepted INTEGER NOT NULL, reason TEXT, detail TEXT);
    CREATE INDEX observations_ts ON observations (ts);
    CREATE TABLE epic_runs (
        ts INTEGER PRIMARY KEY, raw REAL, usd REAL, status TEXT NOT NULL,
        markets INTEGER NOT NULL, volume_usd REAL, spread REAL);
    CREATE TABLE majors (
        ts INTEGER NOT NULL, asset TEXT NOT NULL, usd REAL NOT NULL, venues INTEGER NOT NULL,
        PRIMARY KEY (ts, asset));
    CREATE TABLE series (
        res INTEGER NOT NULL, code TEXT NOT NULL, ts INTEGER NOT NULL, value REAL NOT NULL,
        PRIMARY KEY (res, code, ts));
    CREATE TABLE fx_daily (
        day TEXT NOT NULL, code TEXT NOT NULL, rate REAL NOT NULL, source TEXT NOT NULL,
        PRIMARY KEY (code, day));
    """,
]
DOWN: list[str] = [
    "DROP TABLE fx_daily; DROP TABLE series; DROP TABLE majors; DROP TABLE epic_runs;"
    " DROP TABLE observations; DROP TABLE kv;",
]

#: Series resolutions in seconds, and how long each is kept (None: for good).
RES_5M, RES_1H, RES_1D = 300, 3600, 86400
KEEP_S = {RES_5M: 30 * 86400, RES_1H: 366 * 86400, RES_1D: None}
KEEP_RUNS_S = 30 * 86400


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    migrate(conn)
    return conn


def version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection, target: int | None = None) -> int:
    """Bring the schema to `target` (default: newest), up or down. Returns the version."""
    target = len(UP) if target is None else target
    if not 0 <= target <= len(UP):
        raise ValueError(f"no schema version {target}")
    current = version(conn)
    if current > len(UP):
        raise RuntimeError(f"database schema {current} is newer than this code ({len(UP)})")
    while current != target:
        script, nxt = (UP[current], current + 1) if current < target else (DOWN[current - 1], current - 1)
        conn.executescript(f"BEGIN; {script}; PRAGMA user_version = {nxt}; COMMIT;")
        current = nxt
    return current


# ---------------------------------------------------------------------------- kv

def get(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def put(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, json.dumps(value, separators=(",", ":"))))


# ---------------------------------------------------------------------------- writes

def add_observations(conn: sqlite3.Connection, ts: int,
                     rows: Iterable[tuple[str, str, float | None, bool, str | None, str | None]]) -> None:
    """rows: (source, subject, value, accepted, reason, detail)."""
    conn.executemany(
        "INSERT INTO observations (ts, source, subject, value, accepted, reason, detail) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(ts, s, subj, v, int(a), r, d) for s, subj, v, a, r, d in rows])


def add_run(conn: sqlite3.Connection, ts: int, raw: float | None, usd: float | None, status: str,
            markets: int, volume_usd: float | None, spread: float | None) -> None:
    conn.execute("INSERT OR REPLACE INTO epic_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (ts, raw, usd, status, markets, volume_usd, spread))


def add_majors(conn: sqlite3.Connection, ts: int, majors: dict[str, tuple[float, int]]) -> None:
    conn.executemany("INSERT OR REPLACE INTO majors VALUES (?, ?, ?, ?)",
                     [(ts, a, p, n) for a, (p, n) in majors.items()])


def set_point(conn: sqlite3.Connection, code: str, ts: int, value: float,
              resolutions: Iterable[int] = (RES_5M, RES_1H, RES_1D)) -> None:
    """The value for each resolution's bucket holding `ts`; a later run in the same
    bucket replaces it, so a bucket ends with its last value (its close)."""
    conn.executemany(
        "INSERT INTO series (res, code, ts, value) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(res, code, ts) DO UPDATE SET value = excluded.value",
        [(r, code, ts - ts % r, value) for r in resolutions])


def set_point_if_absent(conn: sqlite3.Connection, res: int, code: str, ts: int, value: float) -> None:
    """For back-fill: never overwrites what a live run stored."""
    conn.execute("INSERT OR IGNORE INTO series (res, code, ts, value) VALUES (?, ?, ?, ?)",
                 (res, code, ts - ts % res, value))


def set_fx(conn: sqlite3.Connection, rows: Iterable[tuple[date, str, float, str]], *, overwrite: bool = True) -> None:
    verb = "INSERT OR REPLACE" if overwrite else "INSERT OR IGNORE"
    conn.executemany(f"{verb} INTO fx_daily (day, code, rate, source) VALUES (?, ?, ?, ?)",
                     [(d.isoformat(), c, r, s) for d, c, r, s in rows])


def prune(conn: sqlite3.Connection, now: int) -> dict[str, int]:
    gone = {
        "observations": conn.execute("DELETE FROM observations WHERE ts < ?", (now - KEEP_RUNS_S,)).rowcount,
        "epic_runs": conn.execute("DELETE FROM epic_runs WHERE ts < ?", (now - KEEP_RUNS_S,)).rowcount,
        "majors": conn.execute("DELETE FROM majors WHERE ts < ?", (now - KEEP_RUNS_S,)).rowcount,
    }
    for res, keep in KEEP_S.items():
        if keep is not None:
            gone[f"series_{res}"] = conn.execute("DELETE FROM series WHERE res = ? AND ts < ?",
                                                 (res, now - keep)).rowcount
    return gone


# ---------------------------------------------------------------------------- reads

def series(conn: sqlite3.Connection, res: int, code: str, since: int) -> dict[int, float]:
    return dict(conn.execute("SELECT ts, value FROM series WHERE res = ? AND code = ? AND ts >= ? ORDER BY ts",
                             (res, code, since)).fetchall())


def first_ts(conn: sqlite3.Connection, res: int, code: str) -> int | None:
    row = conn.execute("SELECT MIN(ts) FROM series WHERE res = ? AND code = ?", (res, code)).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def fx_history(conn: sqlite3.Connection, code: str) -> list[tuple[str, float]]:
    """[(day, rate per USD)] oldest first."""
    return [(d, r) for d, r in conn.execute("SELECT day, rate FROM fx_daily WHERE code = ? ORDER BY day", (code,))]


def run_near(conn: sqlite3.Connection, ts: int, within: int) -> float | None:
    """The published EPIC/USD of the run closest to `ts`, within `within` seconds."""
    row = conn.execute(
        "SELECT usd FROM epic_runs WHERE usd IS NOT NULL AND ts BETWEEN ? AND ? ORDER BY ABS(ts - ?) LIMIT 1",
        (ts - within, ts + within, ts)).fetchone()
    return float(row[0]) if row else None
