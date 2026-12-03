"""Seed the history once: EPIC daily closes from NonKYC's candles, FX per day from the
ECB's history file and Frankfurter's time series. Never overwrites what a live run stored,
so it can be run again safely.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

from . import sources, store
from .config import RatesConfig
from .http import Fetcher

CANDLE_CHUNK_DAYS = 300
FF_CHUNK_DAYS = 60
BIG = 32 * 1024 * 1024


async def epic_daily(conn: sqlite3.Connection, cfg: RatesConfig, fetcher: Fetcher, since: date, until: date) -> int:
    """EPIC/USDT daily closes, taken as USD (the live USDT check is not possible back then)."""
    n = 0
    start = since
    while start <= until:
        end = min(start + timedelta(days=CANDLE_CHUNK_DAYS), until + timedelta(days=1))
        params = {"symbol": "EPIC/USDT", "resolution": "1440",
                  "from": str(int(datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp())),
                  "to": str(int(datetime(end.year, end.month, end.day, tzinfo=UTC).timestamp()))}
        data = await fetcher.get(cfg.sources.nonkyc.candles_url, params=params)
        for c in sources.nonkyc_candles(data):
            ts = int(datetime(c.day.year, c.day.month, c.day.day, tzinfo=UTC).timestamp())
            store.set_point_if_absent(conn, store.RES_1D, "epic", ts, c.close)
            n += 1
        start = end
    return n


async def fx_ecb(conn: sqlite3.Connection, cfg: RatesConfig, fetcher: Fetcher, since: date) -> int:
    data = await fetcher.get(cfg.sources.ecb.hist_url, max_bytes=BIG)
    rows = [(day, code, rate, "ecb") for day, rates in sources.ecb_history(data).items() if day >= since
            for code, rate in rates.items()]
    store.set_fx(conn, rows, overwrite=False)
    return len(rows)


async def fx_frankfurter(conn: sqlite3.Connection, cfg: RatesConfig, fetcher: Fetcher, since: date,
                         until: date) -> int:
    n = 0
    start = since
    while start <= until:
        end = min(start + timedelta(days=FF_CHUNK_DAYS - 1), until)
        data = await fetcher.get(cfg.sources.frankfurter.url, max_bytes=BIG,
                                 params={"base": "USD", "from": start.isoformat(), "to": end.isoformat()})
        rows = [(day, code, rate, "frankfurter") for day, rates in sources.frankfurter_series(data).items()
                for code, rate in rates.items()]
        store.set_fx(conn, rows, overwrite=False)
        n += len(rows)
        start = end + timedelta(days=1)
    return n
