"""The files under /api/v1/rates/: payloads, history series, and atomic writes.

Every file is written to a temporary name in the same directory and renamed over the
old one, so a reader sees the old file or the new one and never half of either. Files
are mode 0644: nginx serves them, the collector alone writes them.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from bisect import bisect_right
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import store
from .sign import CURRENCIES_TYPE, HISTORY_TYPE, RATES_TYPE, dumps, envelope, fmt_ts

#: (name, step in seconds, points or None for "from the first day", source resolution)
SERIES = (
    ("1d", 300, 288, store.RES_5M),
    ("7d", 3600, 168, store.RES_1H),
    ("30d", 14400, 180, store.RES_1H),
    ("1y", 86400, 365, store.RES_1D),
    ("all", 604800, None, store.RES_1D),
)

#: daily/<code>.json: one point a day from the first stored day, for past-rate lookups
#: (a wallet's CSV export). Named "all" so a reader of history files reads it unchanged.
DAILY = (("all", 86400, None, store.RES_1D),)


def sig(x: float, digits: int = 6) -> float:
    """`x` to `digits` significant digits."""
    return float(f"{x:.{digits}g}")


def write_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def next_serial(conn: sqlite3.Connection, name: str, now: datetime) -> int:
    """Unix seconds, and always above the last serial of this file (a clock step back or
    two writes in one second still give a larger serial)."""
    serials: dict[str, int] = store.get(conn, "serials") or {}
    serial = max(int(now.timestamp()), serials.get(name, 0) + 1)
    serials[name] = serial
    store.put(conn, "serials", serials)
    return serial


def json_bytes(obj: Any) -> bytes:
    """Plain (unsigned) JSON files: compact UTF-8."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


# ---------------------------------------------------------------------------- latest

def rates_map(epic_usd: float, fx: dict[str, float], crypto_usd: dict[str, float], served: set[str]) -> dict[str, float]:
    """Price of 1 EPIC in every served currency. `fx`: units per USD; `crypto_usd`: USD
    per coin. Keys lower case, sorted."""
    out = {"usd": sig(epic_usd)}
    for code, per_usd in fx.items():
        c = code.lower()
        if c in served and c != "usd":
            out[c] = sig(epic_usd * per_usd)
    for code, usd in crypto_usd.items():
        c = code.lower()
        if c in served and usd > 0:
            out[c] = sig(epic_usd / usd)
    return dict(sorted(out.items()))


def latest_payload(*, serial: int, now: datetime, days: float, epic: dict[str, Any], fx_date: date | None,
                   rates: dict[str, float], fx_age_days: dict[str, int]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": 1, "serial": serial, "issued_at": fmt_ts(now), "as_of": fmt_ts(now),
        "expires_at": fmt_ts(now + timedelta(days=days)), "epic": epic,
        "fx_date": fx_date.isoformat() if fx_date else None, "rates": rates,
    }
    if fx_age_days:
        payload["fx_age_days"] = dict(sorted(fx_age_days.items()))
    return payload


def legacy_price(*, now: datetime, epic_as_of: datetime, rates: dict[str, float], codes: tuple[str, ...],
                 source: str) -> bytes:
    """The old `/api/v1/price.json` shape (wallets before the rates API read it)."""
    body = {
        "schema": 1, "coin": "epic-cash", "source": source,
        "updated_at": fmt_ts(now), "source_updated_at": fmt_ts(epic_as_of),
        "prices": {c: rates[c] for c in codes if c in rates},
    }
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------- currencies

def currencies_list(meta: list[dict[str, Any]], served: set[str]) -> list[dict[str, Any]]:
    return [m for m in meta if m["code"] in served]


def currencies_digest(currencies: list[dict[str, Any]]) -> str:
    return hashlib.sha256(dumps(currencies)).hexdigest()


def currencies_payload(*, serial: int, now: datetime, days: float, currencies: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": 1, "serial": serial, "issued_at": fmt_ts(now),
            "expires_at": fmt_ts(now + timedelta(days=days)), "currencies": currencies}


# ---------------------------------------------------------------------------- history

def _buckets(src: dict[int, float], step: int) -> dict[int, float]:
    """Downsample: each bucket takes the last source point inside it."""
    out: dict[int, float] = {}
    for ts in sorted(src):
        out[ts - ts % step] = src[ts]
    return out


class Converter:
    """EPIC/USD to EPIC in one currency, at any time."""

    def __init__(self, conn: sqlite3.Connection, code: str, kind: str):
        self.code, self.kind = code, kind
        self.conn = conn
        self._fx_days: list[int] = []
        self._fx_rates: list[float] = []
        self._coin: dict[tuple[int, int], dict[int, float]] = {}
        if kind in ("fiat", "metal") and code != "usd":
            for day, rate in store.fx_history(conn, code.upper()):
                d = date.fromisoformat(day)
                self._fx_days.append(int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()))
                self._fx_rates.append(rate)

    def coin(self, res: int, since: int) -> dict[int, float]:
        if (res, since) not in self._coin:
            self._coin[(res, since)] = store.series(self.conn, res, self.code, since)
        return self._coin[(res, since)]

    def factor(self, ts: int, res: int, step: int, since: int) -> float | None:
        if self.code == "usd":
            return 1.0
        if self.kind == "crypto":
            coin = _buckets(self.coin(res, since), step)
            usd = coin.get(ts - ts % step)
            return 1 / usd if usd else None
        if not self._fx_days:
            return None
        i = bisect_right(self._fx_days, ts)
        if i:
            return self._fx_rates[i - 1]
        # Before the first stored rate: use it if it is less than a week later.
        return self._fx_rates[0] if self._fx_days[0] - ts <= 7 * 86400 else None


def history_series(conn: sqlite3.Connection, code: str, kind: str, now: datetime,
                   epic_cache: dict[tuple[int, int], dict[int, float]] | None = None,
                   series: tuple[tuple[str, int, int | None, int], ...] = SERIES) -> dict[str, Any]:
    """EPIC in `code` for each series (SERIES for history/, DAILY for daily/); None where
    no rate is known."""
    conv = Converter(conn, code, kind)
    now_s = int(now.timestamp())
    first_day = store.first_ts(conn, store.RES_1D, "epic")
    out: dict[str, Any] = {}
    cache = epic_cache if epic_cache is not None else {}
    for name, step, points, res in series:
        end = now_s - now_s % step
        if points is None:
            start = (first_day - first_day % step) if first_day is not None else end
        else:
            start = end - (points - 1) * step
        key = (res, step)
        if key not in cache:
            cache[key] = _buckets(store.series(conn, res, "epic", start - step), step)
        epic = cache[key]
        values: list[float | None] = []
        for ts in range(start, end + 1, step):
            usd = epic.get(ts)
            f = conv.factor(ts, res, step, start - step) if usd is not None else None
            values.append(sig(usd * f) if usd is not None and f is not None else None)
        out[name] = {"step": step, "start": start, "v": values}
    return out


def history_payload(*, serial: int, now: datetime, days: float, code: str, series: dict[str, Any]) -> dict[str, Any]:
    return {"schema": 1, "serial": serial, "issued_at": fmt_ts(now), "expires_at": fmt_ts(now + timedelta(days=days)),
            "code": code, "as_of": fmt_ts(now), "series": series}


def sign_to(path: Path, payload: dict[str, Any], ptype: str, key: Ed25519PrivateKey | None) -> int:
    """Write the file: a DSSE envelope when there is a key, else the bare payload (same
    JSON, no envelope), which `board.read_payload` and plain-JSON readers both take."""
    data = envelope(payload, ptype, key) if key is not None else json_bytes(payload)
    write_atomic(path, data)
    return len(data)


__all__ = ["CURRENCIES_TYPE", "HISTORY_TYPE", "RATES_TYPE", "sign_to", "write_atomic"]
