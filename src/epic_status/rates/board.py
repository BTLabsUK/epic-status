"""The rates collector as the status board sees it: the Rates page's figures, the
board's one-line price, and the health check.

The board and the collector share only the output directory. The board reads
`health.json` (plain), and the payloads of `latest.json` and `history/usd.json` without
checking their signatures: these are files this host wrote a minute ago, and the page only
shows them. Clients that act on the rates verify them (FORMAT.md).

The health check, `GET /rates/ok` on the board, which an external monitor polls (docs/rates.md): 503
with one line naming the problem, 200 when all is well. The monitor sends the alerts. Problems:
  - EPIC stale: the collector says `stale`, or has no price at all;
  - a source failing for over `alarms.source_down_s` (1 h);
  - `latest.json` or `health.json` older than `alarms.files_old_s` (10 min): the timer or the
    collector is broken.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import Alarms

CHART_W, CHART_H = 300.0, 90.0

CREDITS: Sequence[tuple[str, str, str]] = (
    ("NonKYC", "https://nonkyc.io", "EPIC/USDT, EPIC/XMR and XMR/USDT markets"),
    ("Coinbase Exchange", "https://exchange.coinbase.com", "BTC, ETH, LTC, SOL and USDT in USD"),
    ("Kraken", "https://www.kraken.com", "BTC, ETH, LTC, SOL, XMR, USDT and USDC in USD"),
    ("Bitstamp", "https://www.bitstamp.net", "BTC, ETH, LTC, SOL, USDT and USDC in USD"),
    ("Frankfurter", "https://frankfurter.dev", "daily FX rates from central banks"),
    ("European Central Bank", "https://www.ecb.europa.eu", "euro reference rates (check and fallback)"),
    ("Narodowy Bank Polski", "https://nbp.pl", "tables A and B (check and fallback)"),
    ("CoinGecko", "https://www.coingecko.com", "EPIC price, compared only, never served"),
    ("Unicode CLDR and SIX (ISO 4217)", "https://cldr.unicode.org", "currency names, symbols and digits"),
)


def read_payload(path: Path) -> dict[str, Any] | None:
    """The payload of one of the published files, or None if it is missing or unreadable.

    A signed file is a DSSE envelope around the payload; an instance without a signing key
    publishes the payload itself. Both read the same here (the board only displays them)."""
    try:
        doc = json.loads(path.read_bytes())
        if isinstance(doc, dict) and "payloadType" in doc:
            doc = json.loads(base64.b64decode(doc["payload"], validate=True))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return doc if isinstance(doc, dict) else None


def is_signed(path: Path) -> bool:
    """True when the file is a DSSE envelope, False for a plain payload or a missing file."""
    try:
        doc = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and "payloadType" in doc


def read_health(out: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((out / "health.json").read_bytes())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


# ---------------------------------------------------------------------------- alarms

def problems(health: dict[str, Any] | None, now: datetime, cfg: Alarms) -> dict[str, str]:
    """Each current problem by a stable key, with a one-line description."""
    if health is None:
        return {"files": "rates health.json is missing or unreadable"}
    out: dict[str, str] = {}
    as_of = _ts(health.get("as_of"))
    if as_of is None or (now - as_of).total_seconds() > cfg.files_old_s:
        age = "never" if as_of is None else f"{int((now - as_of).total_seconds() // 60)} min ago"
        out["files"] = f"rates files not updated (last run {age})"
    epic = health.get("epic") or {}
    if epic.get("usd") is None or epic.get("status") == "stale":
        out["epic"] = f"EPIC price is {epic.get('status') or 'missing'}"
    for s in health.get("sources") or []:
        if s.get("ok") or s.get("kind") == "meta":
            continue
        last_ok = _ts(s.get("last_ok"))
        down_s = None if last_ok is None else (now - last_ok).total_seconds()
        if down_s is None or down_s > cfg.source_down_s:
            since = "never answered" if down_s is None else f"down {int(down_s // 60)} min"
            out[f"source:{s.get('id')}"] = f"{s.get('id')} {since}: {s.get('last_error') or 'error'}"
    return out


def check(out: Path, now: datetime, cfg: Alarms) -> str | None:
    """None when the rates are healthy, otherwise one line naming every problem, for
    `GET /rates/ok`. Looks at `health.json` and the age of `latest.json` on disk."""
    if not out.is_dir():
        return "rates directory missing"
    found = problems(read_health(out), now, cfg)
    try:
        latest_age = now.timestamp() - (out / "latest.json").stat().st_mtime
    except OSError:
        found["latest"] = "latest.json missing"
    else:
        if latest_age > cfg.files_old_s:
            found["latest"] = f"latest.json not updated for {int(latest_age // 60)} min"
    return "; ".join(found[k] for k in sorted(found)) or None


# ---------------------------------------------------------------------------- page

def fmt_price(usd: float | None) -> str:
    if usd is None:
        return "–"
    if usd >= 1000:
        return f"${usd:,.0f}"
    if usd >= 1:
        return f"${usd:,.2f}"
    return f"${usd:.4f}"


def fmt_pct(x: float | None, digits: int = 1) -> str:
    return "–" if x is None else f"{x * 100:+.{digits}f}%"


def fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    s = int(seconds)
    if s < 120:
        return f"{s} s"
    if s < 7200:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def chart(series: dict[str, Any] | None) -> dict[str, Any] | None:
    """An SVG path for one history series ({start, step, v}), the geometry in attributes."""
    if not series:
        return None
    values: list[float | None] = list(series.get("v") or [])
    points = [(i, float(v)) for i, v in enumerate(values) if v is not None]
    if len(points) < 2:
        return None
    lo = min(v for _, v in points)
    hi = max(v for _, v in points)
    span = hi - lo or hi or 1.0
    n = max(len(values) - 1, 1)
    d: list[str] = []
    prev = -2
    for i, v in points:
        x = i / n * CHART_W
        y = CHART_H - 4 - (v - lo) / span * (CHART_H - 8)
        d.append(f"{'L' if i == prev + 1 else 'M'}{x:.1f} {y:.1f}")
        prev = i
    first, last = points[0][1], points[-1][1]
    return {"d": " ".join(d), "lo": fmt_price(lo), "hi": fmt_price(hi),
            "change": fmt_pct(last / first - 1 if first else None),
            "up": last >= first}


def view(out: Path, now: datetime) -> dict[str, Any]:
    """Everything the Rates page shows, from the collector's output directory."""
    health = read_health(out)
    latest = read_payload(out / "latest.json")
    hist = read_payload(out / "history" / "usd.json")
    epic = (health or {}).get("epic") or {}
    as_of = _ts((health or {}).get("as_of"))
    age = None if as_of is None else (now - as_of).total_seconds()
    gap = epic.get("coingecko") or None
    markets = [{
        "id": m.get("id", ""), "pair": str(m.get("id", "")).split(":")[-1].replace("_", "/"),
        "usd": fmt_price(m.get("usd")), "volume": f"${m['volume_usd']:,.0f}" if m.get("volume_usd") else "–",
        "spread": fmt_pct(m.get("spread"), 2) if m.get("spread") is not None else "–",
        "age": fmt_age(m.get("age_s")), "used": bool(m.get("used")),
        "why": m.get("reason") or m.get("note") or "",
    } for m in epic.get("markets_detail") or []]
    sources = [{
        "id": s.get("id", ""), "kind": s.get("kind", ""), "ok": bool(s.get("ok")),
        "last_ok": fmt_age(s.get("age_s")) if s.get("last_ok") else "never",
        "error": s.get("last_error") if not s.get("ok") else (s.get("detail") or ""),
        "held": s.get("backoff_until"),
    } for s in (health or {}).get("sources") or [] if s.get("kind") != "meta"]
    fxh = (health or {}).get("fx") or {}
    files = (health or {}).get("files") or {}
    series = ((hist or {}).get("series") or {}).get("7d")
    return {
        "available": health is not None,
        "signed": is_signed(out / "latest.json"),
        "as_of": (health or {}).get("as_of"), "age": fmt_age(age),
        "fresh": age is not None and age < 600,
        "price": fmt_price(epic.get("usd")), "usd": epic.get("usd"),
        "status": epic.get("status") or "missing",
        "price_as_of": epic.get("as_of"),
        "change_24h": fmt_pct(epic.get("change_24h")) if epic.get("change_24h") is not None else None,
        "volume": f"${epic['volume_usd_24h']:,.0f}" if epic.get("volume_usd_24h") else "–",
        "markets_used": epic.get("markets") or 0,
        "spread": fmt_pct(epic.get("spread"), 2) if epic.get("spread") is not None else None,
        "held": bool(epic.get("held")),
        "markets": markets,
        "coingecko": None if not gap else {"price": fmt_price(gap.get("usd")), "gap": fmt_pct(gap.get("gap"), 2),
                                           "as_of": gap.get("as_of"), "wide": abs(float(gap.get("gap") or 0)) > 0.05},
        "majors": [{"asset": a, "price": fmt_price(m.get("usd")), "venues": m.get("venues")}
                   for a, m in ((health or {}).get("majors") or {}).items()],
        "fx_date": fxh.get("date"), "fx_count": fxh.get("currencies") or 0,
        "fx_sources": fxh.get("sources") or {}, "fx_old": sorted((fxh.get("old") or {}).items()),
        "fx_notes": sorted((fxh.get("notes") or {}).items()),
        "served": files.get("served") or (len((latest or {}).get("rates") or {})),
        "serial": files.get("latest_serial"),
        "sources": sources,
        "chart": chart(series),
        "credits": CREDITS,
    }


def price_line(out: Path) -> dict[str, Any] | None:
    """The board's compact price: None when there is no price worth showing."""
    health = read_health(out)
    epic = (health or {}).get("epic") or {}
    if epic.get("usd") is None:
        return None
    return {"price": fmt_price(epic["usd"]), "status": epic.get("status") or "ok",
            "change": fmt_pct(epic.get("change_24h")) if epic.get("change_24h") is not None else None,
            "up": (epic.get("change_24h") or 0) >= 0}
