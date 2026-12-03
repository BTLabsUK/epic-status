"""The rates as plain JSON answers: /api/v1/currencies and /api/v1/price/.

Read from the collector's published files (latest.json, currencies.json, history/,
daily/), signed or not, so the answers are the signed files' numbers and nothing else.
Each file is parsed once per change on disk (mtime and size), not once per request.

Prices keep the files' precision (6 significant digits); the inverse (a currency priced in
EPIC) and amounts are rounded to the same.
"""

from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .board import read_payload
from .publish import sig
from .sign import fmt_ts

CODE = re.compile(r"[a-z0-9]{2,10}")
RANGES = ("1d", "7d", "30d", "1y", "all")
#: For `at`: the finest series that covers the time first. (file, series, resolution)
AT_SERIES = (
    ("history", "1d", "5m"),
    ("history", "7d", "1h"),
    ("history", "30d", "4h"),
    ("daily", "all", "1d"),
    ("history", "1y", "1d"),
    ("history", "all", "1w"),
)
MAX_AMOUNT = 1e15


class QueryError(Exception):
    """An answer other than 200: 400 for a bad parameter, 404 for an unknown currency or
    no known rate, 503 when the collector's files are missing."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class Files:
    """The published payloads, cached by mtime and size."""

    def __init__(self, out: Path):
        self.out = out
        self._cache: dict[str, tuple[int, int, dict[str, Any] | None]] = {}
        self._lock = threading.Lock()

    def get(self, name: str) -> dict[str, Any] | None:
        path = self.out / name
        try:
            st = path.stat()
        except OSError:
            return None
        with self._lock:
            hit = self._cache.get(name)
            if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
                return hit[2]
        payload = read_payload(path)
        with self._lock:
            self._cache[name] = (st.st_mtime_ns, st.st_size, payload)
        return payload

    def latest(self) -> dict[str, Any]:
        doc = self.get("latest.json")
        if not doc or not isinstance(doc.get("rates"), dict) or not isinstance(doc.get("epic"), dict):
            raise QueryError(503, "no rates published yet")
        return doc


@dataclass(frozen=True)
class Pair:
    code: str          # the currency, lowercase
    inverse: bool      # True: the currency priced in EPIC

    @property
    def name(self) -> str:
        return f"{self.code.upper()}/EPIC" if self.inverse else f"EPIC/{self.code.upper()}"


def pair(base: str, quote: str, rates: dict[str, Any]) -> Pair:
    """EPIC/<code> or <code>/EPIC, case-insensitive. The code must be one the files carry."""
    base, quote = base.lower(), quote.lower()
    if base == "epic" and quote == "epic":
        raise QueryError(400, "one side is epic, the other a currency")
    if base == "epic":
        code, inverse = quote, False
    elif quote == "epic":
        code, inverse = base, True
    else:
        raise QueryError(400, "one side must be epic: /api/v1/price/epic/{code} or /api/v1/price/{code}/epic")
    if not CODE.fullmatch(code) or not isinstance(rates.get(code), (int, float)):
        raise QueryError(404, "unknown currency; the list is at /api/v1/currencies")
    return Pair(code, inverse)


def _value(rate: float, p: Pair) -> float:
    return sig(1 / rate) if p.inverse else rate


def parse_amount(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        amount = float(raw)
    except ValueError:
        raise QueryError(400, "amount is a number, e.g. amount=250") from None
    if not math.isfinite(amount) or amount < 0 or amount > MAX_AMOUNT:
        raise QueryError(400, "amount is a number from 0 to 1e15")
    return amount


def parse_at(raw: str | None, now: datetime) -> int | None:
    """A date (2026-11-30, midnight UTC), a date and time (ISO 8601; UTC unless it has an
    offset), or unix seconds."""
    if raw is None:
        return None
    raw = raw.strip()
    t: float
    if re.fullmatch(r"\d{1,12}(\.\d+)?", raw):
        t = float(raw)
    else:
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                d = date.fromisoformat(raw)
                dt = datetime(d.year, d.month, d.day, tzinfo=UTC)
            else:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00").replace("z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
        except ValueError:
            raise QueryError(400, "at is a date (2026-11-30), an ISO 8601 time or unix seconds") from None
        t = dt.timestamp()
    if t > now.timestamp() + 60:
        raise QueryError(400, "at is in the future")
    return int(t)


def currencies(files: Files) -> dict[str, Any]:
    latest = files.latest()
    doc = files.get("currencies.json") or {}
    rates = latest["rates"]
    out = []
    for c in doc.get("currencies") or []:
        if not isinstance(c, dict) or c.get("code") not in rates:
            continue
        names = c.get("names")
        en = names.get("en") if isinstance(names, dict) else None
        out.append({"code": c["code"], "name": en or c["code"].upper(), "kind": c.get("kind"),
                    "symbol": c.get("symbol"), "digits": c.get("digits")})
    return {"as_of": latest.get("as_of"), "count": len(out), "currencies": out}


def _head(latest: dict[str, Any]) -> dict[str, Any]:
    epic = latest["epic"]
    return {"as_of": epic.get("as_of") or latest.get("as_of"), "status": epic.get("status")}


def all_prices(files: Files) -> dict[str, Any]:
    latest = files.latest()
    prices = {k: v for k, v in sorted(latest["rates"].items()) if isinstance(v, (int, float))}
    return {"base": "EPIC", **_head(latest), "prices": prices}


def _at(files: Files, p: Pair, at: int) -> tuple[float, int, str]:
    """The rate in the finest series that has one for the bucket holding `at`."""
    for file, name, resolution in AT_SERIES:
        doc = files.get(f"{file}/{p.code}.json")
        s = (doc or {}).get("series", {}).get(name)
        if not isinstance(s, dict):
            continue
        step, start, values = s.get("step"), s.get("start"), s.get("v")
        if not isinstance(step, int) or not isinstance(start, int) or not isinstance(values, list) or step <= 0:
            continue
        i = (at - start) // step
        if 0 <= i < len(values) and isinstance(values[i], (int, float)) and values[i] > 0:
            return float(values[i]), start + i * step, resolution
    raise QueryError(404, "no rate known at that time")


def price(files: Files, base: str, quote: str, *, amount: float | None = None, at: int | None = None) -> dict[str, Any]:
    latest = files.latest()
    p = pair(base, quote, latest["rates"])
    out: dict[str, Any] = {"pair": p.name, "base": "EPIC" if not p.inverse else p.code.upper(),
                           "quote": p.code.upper() if not p.inverse else "EPIC"}
    if at is None:
        rate = float(latest["rates"][p.code])
        out.update(price=_value(rate, p), **_head(latest))
    else:
        rate, bucket, resolution = _at(files, p, at)
        out.update(price=_value(rate, p), at=fmt_ts(datetime.fromtimestamp(at, UTC)),
                   time=fmt_ts(datetime.fromtimestamp(bucket, UTC)), resolution=resolution)
    if amount is not None:
        out.update(amount=amount, value=sig(amount * out["price"]))
    return out


def history(files: Files, base: str, quote: str, range_: str) -> dict[str, Any]:
    if range_ not in RANGES:
        raise QueryError(400, "range is one of 1d, 7d, 30d, 1y, all")
    latest = files.latest()
    p = pair(base, quote, latest["rates"])
    doc = files.get(f"history/{p.code}.json") or {}
    s = doc.get("series", {}).get(range_)
    if not isinstance(s, dict) or not isinstance(s.get("v"), list):
        raise QueryError(503, "no history published yet")
    step, start = int(s["step"]), int(s["start"])
    points = [{"time": fmt_ts(datetime.fromtimestamp(start + i * step, UTC)),
               "price": _value(float(v), p) if isinstance(v, (int, float)) and v > 0 else None}
              for i, v in enumerate(s["v"])]
    return {"pair": p.name, "range": range_, "step": step, "as_of": doc.get("as_of"), "points": points}
