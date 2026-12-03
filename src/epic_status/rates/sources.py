"""Strict parsers for every source's answer. Pure: bytes in, typed values out.

A parser raises `ParseError` on anything it does not expect (a missing field, a price
that is not a positive finite number, an unknown shape). The caller records the reason
on the source's health and moves on; no partial answer is half-used.
"""

from __future__ import annotations

import csv
import io
import json
import math
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any


class ParseError(ValueError):
    pass


def _json(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ParseError(f"not JSON: {exc.__class__.__name__}") from None


def _num(value: object, field: str, *, positive: bool = True, allow_zero: bool = False) -> float:
    """A finite number from a JSON number or numeric string."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ParseError(f"{field}: not a number")
    try:
        x = float(value)
    except ValueError:
        raise ParseError(f"{field}: not a number") from None
    if not math.isfinite(x):
        raise ParseError(f"{field}: not finite")
    if positive and (x < 0 or (x == 0 and not allow_zero)):
        raise ParseError(f"{field}: not positive")
    return x


def _date(value: object, field: str) -> date:
    if not isinstance(value, str):
        raise ParseError(f"{field}: not a date")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ParseError(f"{field}: not a date") from None


# ---------------------------------------------------------------------------- markets

@dataclass(frozen=True)
class Ticker:
    """One exchange market as the aggregation needs it. Volume is in the base asset."""

    symbol: str
    last: float
    bid: float | None
    ask: float | None
    last_trade_at: datetime | None
    base_volume: float
    active: bool


def nonkyc_market(data: bytes, symbol: str) -> Ticker:
    """`GET /api/v2/market/getbysymbol/<SYM>`: ticker and market status in one answer."""
    d = _json(data)
    if not isinstance(d, dict):
        raise ParseError("not an object")
    want = symbol.replace("_", "/")
    if d.get("symbol") != want:
        raise ParseError(f"symbol {d.get('symbol')!r}, expected {want!r}")
    for flag in ("isActive", "isPaused"):
        if not isinstance(d.get(flag), bool):
            raise ParseError(f"{flag}: not a boolean")
    bid = _num(d["bestBid"], "bestBid", allow_zero=True) if d.get("bestBid") not in (None, "") else 0.0
    ask = _num(d["bestAsk"], "bestAsk", allow_zero=True) if d.get("bestAsk") not in (None, "") else 0.0
    ts = d.get("lastTradeAt")
    if ts is not None and (isinstance(ts, bool) or not isinstance(ts, int) or ts <= 0):
        raise ParseError("lastTradeAt: not a timestamp")
    return Ticker(
        symbol=symbol,
        last=_num(d.get("lastPrice"), "lastPrice"),
        bid=bid or None,
        ask=ask or None,
        last_trade_at=datetime.fromtimestamp(ts / 1000, UTC) if ts else None,
        base_volume=_num(d.get("volume"), "volume", allow_zero=True),
        active=d["isActive"] and not d["isPaused"],
    )


@dataclass(frozen=True)
class Candle:
    day: date
    close: float
    volume: float


def nonkyc_candles(data: bytes) -> list[Candle]:
    d = _json(data)
    if not isinstance(d, dict) or not isinstance(d.get("bars"), list):
        if isinstance(d, dict) and isinstance(d.get("meta"), dict) and d["meta"].get("noData"):
            return []
        raise ParseError("no bars")
    out = []
    for bar in d["bars"]:
        if not isinstance(bar, dict) or not isinstance(bar.get("time"), int):
            raise ParseError("bad bar")
        out.append(Candle(datetime.fromtimestamp(bar["time"] / 1000, UTC).date(),
                          _num(bar.get("close"), "close"), _num(bar.get("volume"), "volume", allow_zero=True)))
    return out


# ---------------------------------------------------------------------------- majors

def coinbase_ticker(data: bytes) -> float:
    d = _json(data)
    if not isinstance(d, dict):
        raise ParseError("not an object")
    return _num(d.get("price"), "price")


def kraken_tickers(data: bytes, pairs: dict[str, str]) -> dict[str, float]:
    """{asset: last} for the configured result keys present in the answer."""
    d = _json(data)
    if not isinstance(d, dict) or not isinstance(d.get("result"), dict):
        raise ParseError("no result")
    if d.get("error"):
        raise ParseError(f"error: {str(d['error'])[:80]}")
    out = {}
    for asset, key in pairs.items():
        t = d["result"].get(key)
        if t is None:
            continue
        if not isinstance(t, dict) or not isinstance(t.get("c"), list) or not t["c"]:
            raise ParseError(f"{key}: bad ticker")
        out[asset] = _num(t["c"][0], f"{key}.c")
    return out


def bitstamp_tickers(data: bytes, pairs: dict[str, str]) -> dict[str, float]:
    d = _json(data)
    if not isinstance(d, list):
        raise ParseError("not a list")
    by_pair = {t.get("pair"): t for t in d if isinstance(t, dict)}
    out = {}
    for asset, pair in pairs.items():
        t = by_pair.get(pair)
        if t is not None:
            out[asset] = _num(t.get("last"), f"{pair}.last")
    return out


def coingecko_epic(data: bytes) -> float:
    d = _json(data)
    try:
        return _num(d["epic-cash"]["usd"], "usd")
    except (KeyError, TypeError):
        raise ParseError("no epic-cash.usd") from None


# ---------------------------------------------------------------------------- FX

@dataclass(frozen=True)
class Quote:
    """Units of `code` per 1 USD, as of `day`."""

    rate: float
    day: date


def frankfurter_rates(data: bytes) -> dict[str, Quote]:
    """`/v2/rates?base=USD`: a list of {date, base, quote, rate}."""
    d = _json(data)
    if not isinstance(d, list) or not d:
        raise ParseError("not a non-empty list")
    out: dict[str, Quote] = {}
    for row in d:
        if not isinstance(row, dict) or row.get("base") != "USD" or not isinstance(row.get("quote"), str):
            raise ParseError("bad row")
        out[row["quote"].upper()] = Quote(_num(row.get("rate"), "rate"), _date(row.get("date"), "date"))
    return out


def frankfurter_series(data: bytes) -> dict[date, dict[str, float]]:
    """The same list form across a date range: {day: {code: per USD}}."""
    d = _json(data)
    if not isinstance(d, list):
        raise ParseError("not a list")
    out: dict[date, dict[str, float]] = {}
    for row in d:
        if not isinstance(row, dict) or row.get("base") != "USD" or not isinstance(row.get("quote"), str):
            raise ParseError("bad row")
        out.setdefault(_date(row.get("date"), "date"), {})[row["quote"].upper()] = _num(row.get("rate"), "rate")
    return out


_ECB_NS = "{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}"


def ecb_daily(data: bytes) -> dict[str, Quote]:
    """eurofxref-daily.xml, turned into per-USD rates (EUR included)."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise ParseError("not XML") from None
    day_cube = next((c for c in root.iter(f"{_ECB_NS}Cube") if c.get("time")), None)
    if day_cube is None:
        raise ParseError("no dated Cube")
    day = _date(day_cube.get("time"), "time")
    per_eur = {c.get("currency", ""): _num(c.get("rate"), "rate") for c in day_cube if c.get("currency")}
    return {k: Quote(v, day) for k, v in per_eur_to_usd(per_eur).items()}


def per_eur_to_usd(per_eur: dict[str, float]) -> dict[str, float]:
    usd = per_eur.get("USD")
    if not usd:
        raise ParseError("no USD rate")
    out = {code: rate / usd for code, rate in per_eur.items() if code != "USD"}
    out["EUR"] = 1 / usd
    return out


def ecb_history(data: bytes) -> dict[date, dict[str, float]]:
    """eurofxref-hist.zip: {day: {code: per USD}}."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            name = next(n for n in zf.namelist() if n.endswith(".csv"))
            text = zf.read(name).decode("utf-8")
    except (zipfile.BadZipFile, StopIteration, UnicodeDecodeError, KeyError):
        raise ParseError("bad zip") from None
    rows = csv.reader(io.StringIO(text))
    header = [h.strip() for h in next(rows)]
    if not header or header[0] != "Date":
        raise ParseError("bad header")
    out = {}
    for row in rows:
        if not row or not row[0].strip():
            continue
        per_eur = {}
        for code, cell in zip(header[1:], row[1:], strict=False):
            cell = cell.strip()
            if code and cell and cell != "N/A":
                per_eur[code] = _num(cell, code)
        if "USD" in per_eur:
            out[_date(row[0].strip(), "Date")] = per_eur_to_usd(per_eur)
    return out


def nbp_table(data: bytes) -> dict[str, Quote]:
    """NBP table A or B (PLN per unit), turned into per-USD rates (PLN included).
    Table B has no USD: pass the USD mid of table A through `nbp_merge`."""
    d = _json(data)
    if not isinstance(d, list) or not d or not isinstance(d[0], dict):
        raise ParseError("not a table")
    t = d[0]
    day = _date(t.get("effectiveDate"), "effectiveDate")
    if not isinstance(t.get("rates"), list):
        raise ParseError("no rates")
    mids = {}
    for r in t["rates"]:
        if not isinstance(r, dict) or not isinstance(r.get("code"), str):
            raise ParseError("bad rate")
        mids[r["code"].upper()] = _num(r.get("mid"), "mid")
    return {code: Quote(mid, day) for code, mid in mids.items()}


def nbp_per_usd(a: dict[str, Quote], b: dict[str, Quote] | None) -> dict[str, Quote]:
    """PLN mids from tables A and B to per-USD rates, with table A's USD mid."""
    usd = a.get("USD")
    if usd is None:
        raise ParseError("table A has no USD")
    out = {"PLN": Quote(usd.rate, usd.day)}
    for table in (b or {}, a):
        for code, q in table.items():
            if code != "USD":
                out[code] = Quote(usd.rate / q.rate, q.day)
    return out
