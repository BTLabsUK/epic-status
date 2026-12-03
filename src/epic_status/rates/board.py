"""The rates collector as the status board sees it: the Market page's figures, the
board's one-line price, and the health check.

The board and the collector share only the output directory. The board reads
`health.json` (plain), and the payloads of `latest.json` and `history/usd.json` without
checking their signatures: these are files this host wrote a minute ago, and the page only
shows them. Clients that act on the rates verify them (FORMAT.md).

The health check, `GET /market/ok` on the board, which an external monitor polls (docs/rates.md): 503
with one line naming the problem, 200 when all is well. The monitor sends the alerts. Problems:
  - EPIC stale: the collector says `stale`, or has no price at all;
  - a source failing for over `alarms.source_down_s` (1 h);
  - `latest.json` or `health.json` older than `alarms.files_old_s` (10 min): the timer or the
    collector is broken.
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import CRYPTO, Alarms, RatesConfig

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
    `GET /market/ok`. Looks at `health.json` and the age of `latest.json` on disk."""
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

FLAG_DIR = Path(__file__).resolve().parents[1] / "static" / "flags"
SMALL_FLAG_DIR = Path(__file__).resolve().parents[1] / "static" / "flags-small"
FRESH_S = 600
#: How long a market must stay out of the price, or a source unanswered, before the page
#: warns: a minute's wobble is normal on thin markets, an outage is not. The collector's
#: `outage_s` rule when the config is at hand.
OUTAGE_S = 1800.0
CHART_W, CHART_H, CHART_PAD = 600.0, 160.0, 10.0

#: Chart ranges: history series key, switch label, words for the caption and the label.
RANGES: Sequence[tuple[str, str, str]] = (
    ("1d", "1D", "24 hours"),
    ("7d", "7D", "7 days"),
    ("30d", "30D", "30 days"),
    ("1y", "1Y", "1 year"),
    ("all", "All", "all time"),
)
DEFAULT_RANGES = ("30d", "1y", "all")

#: Why a market is left out of the price. A reason not in here shows as "No answer".
REASONS: dict[str, str] = {
    "inactive": "Market closed",
    "crossed_book": "Order book crossed",
    "spread": "Spread too wide",
    "no_trade": "No recent trade",
    "no_book": "No order book",
    "xmr_leg_invalid": "XMR price missing",
    "unknown_quote": "Unknown quote",
    "volume": "Volume too low",
    "split": "Price too far from the other",
    "outlier": "Price too far from the others",
}

#: Source id: display name and what it gives. An unknown id shows its id and kind.
SOURCES: dict[str, tuple[str, str]] = {
    "nonkyc": ("NonKYC", "EPIC markets"),
    "coinbase": ("Coinbase Exchange", "Coin prices"),
    "kraken": ("Kraken", "Coin prices"),
    "bitstamp": ("Bitstamp", "Coin prices"),
    "coingecko": ("CoinGecko", "EPIC price check"),
    "frankfurter": ("Frankfurter", "Fiat and metals"),
    "ecb": ("European Central Bank", "Fiat check"),
    "nbp": ("Narodowy Bank Polski", "Fiat check"),
}

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_HTTP_RE = re.compile(r"HTTP \d{3}")


def fmt_price(usd: float | None) -> str:
    """USD prices of coins: whole dollars from $1,000."""
    if usd is None:
        return "–"
    if usd >= 1000:
        return f"${usd:,.0f}"
    if usd >= 1:
        return f"${usd:,.2f}"
    return f"${usd:.4f}"


def fmt_epic(usd: float | None) -> str:
    """The EPIC price: four decimals below $100, so a move of a coin near one dollar shows."""
    if usd is None:
        return "–"
    return f"${usd:,.2f}" if usd >= 100 else f"${usd:,.4f}"


def fmt_value(x: float | None) -> str:
    """1 EPIC in a currency or coin: five significant digits, at most eight decimals."""
    if x is None or not math.isfinite(x):
        return "–"
    if x == 0:
        return "0"
    exp = math.floor(math.log10(abs(x)))
    decimals = min(8, max(0, 4 - exp))
    text = f"{x:,.{decimals}f}"
    # Rounding can carry into a new digit (9.99996 gives 10.0000): one decimal fewer.
    if decimals and abs(float(text.replace(",", ""))) >= 10.0 ** (exp + 1):
        text = f"{x:,.{decimals - 1}f}"
    return text


def fmt_pct(x: float | None, digits: int = 1) -> str:
    return "–" if x is None else f"{x * 100:+.{digits}f}%"


def fmt_age(seconds: float | None) -> str:
    if seconds is None:
        return "never"
    s = max(0, int(seconds))
    if s < 10:
        return "now"
    if s < 120:
        return f"{s} s"
    if s < 7200:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600} h"
    return f"{s // 86400} d"


def ago(seconds: float | None) -> str:
    """An age in a sentence: "4 min ago"; "now" and "never" stand alone."""
    age = fmt_age(seconds)
    return age if age in ("now", "never") else f"{age} ago"


def fmt_date(d: datetime) -> str:
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def error_word(error: str | None) -> str:
    """The collector's last error as a word for the page. The raw text never reaches it."""
    e = (error or "").strip()
    if e == "HTTP 429":
        return "Rate limited"
    if _HTTP_RE.fullmatch(e):
        return e
    if "Timeout" in e:
        return "Timed out"
    if e.startswith("parse:") or e == "answer too large":
        return "Bad answer"
    if e.endswith("Error"):
        return "No connection"
    return "No answer"


@lru_cache(maxsize=1)
def flag_files() -> frozenset[str]:
    """The flag ids with a file, read once, so a currency without one gets a blank slot."""
    try:
        return frozenset(p.stem for p in FLAG_DIR.glob("*.svg"))
    except OSError:
        return frozenset()


@lru_cache(maxsize=1)
def small_flag_files() -> frozenset[str]:
    """The country flags kept as a small PNG (tools/build_globe_flags.py), read once.

    The currency list shows about 150 flags 20 pixels wide. As SVG they come to over a
    megabyte, a few coats of arms 100 KB each; as PNG about half a kilobyte each. A flag
    without a PNG is still served as its SVG.
    """
    try:
        return frozenset(p.stem for p in SMALL_FLAG_DIR.glob("*.png"))
    except OSError:
        return frozenset()


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _time(value: Any, seconds: bool = False) -> dict[str, str] | None:
    ts = _ts(value)
    if ts is None:
        return None
    return {"iso": value, "text": ts.strftime("%H:%M:%S UTC" if seconds else "%H:%M UTC")}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def usable(series: dict[str, Any] | None) -> bool:
    """A range is offered when at least a third of its slots have a value."""
    values = list((series or {}).get("v") or [])
    have = sum(1 for v in values if _num(v) is not None)
    return have >= 2 and have * 3 >= len(values)


def chart(series: dict[str, Any] | None, words: str = "", whole: bool = False) -> dict[str, Any] | None:
    """One history series ({start, step, v}) as SVG paths, the geometry in attributes."""
    if not series:
        return None
    values = list(series.get("v") or [])
    points = [(i, v) for i, v in ((i, _num(v)) for i, v in enumerate(values)) if v is not None]
    if len(points) < 2:
        return None
    lo = min(v for _, v in points)
    hi = max(v for _, v in points)
    span = hi - lo
    n = max(len(values) - 1, 1)

    def xy(i: int, v: float) -> tuple[float, float]:
        y = CHART_H / 2 if not span else CHART_H - CHART_PAD - (v - lo) / span * (CHART_H - 2 * CHART_PAD)
        return i / n * CHART_W, y

    runs: list[list[tuple[float, float]]] = []
    prev = -2
    for i, v in points:
        if i != prev + 1:
            runs.append([])
        runs[-1].append(xy(i, v))
        prev = i
    line = " ".join("M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in run) for run in runs)
    area = " ".join(
        f"M{run[0][0]:.1f} {CHART_H:.0f} L" + " L".join(f"{x:.1f} {y:.1f}" for x, y in run)
        + f" L{run[-1][0]:.1f} {CHART_H:.0f} Z"
        for run in runs
    )
    lx, ly = runs[-1][-1]
    first, last = points[0][1], points[-1][1]
    change = fmt_pct(last / first - 1 if first else None)
    start = _num(series.get("start"))
    step = _num(series.get("step")) or 0.0
    began = None if start is None else datetime.fromtimestamp(start + points[0][0] * step, UTC)
    low, high = fmt_epic(lo), fmt_epic(hi)
    return {
        "d": line, "area": area, "last": f"M{lx:.1f} {ly:.1f}h0",
        "lo": low, "hi": high, "change": change, "up": last >= first,
        "start": "" if began is None else fmt_date(began),
        "when": words if whole else f"in {words}",
        "label": f"EPIC in USD over {words}: {change}, from {low} to {high}",
    }


def _cell(c: dict[str, Any], rate: float, old: dict[str, int]) -> dict[str, Any]:
    code = str(c.get("code") or "").lower()
    flag_id = c.get("flag")
    small = isinstance(flag_id, str) and flag_id in small_flag_files()
    has_flag = small or (isinstance(flag_id, str) and flag_id in flag_files())
    symbol = c.get("narrow") or c.get("symbol") or ""
    if not isinstance(symbol, str) or symbol.lower() == code:
        symbol = ""
    name = str((c.get("names") or {}).get("en") or code.upper())
    digits = c.get("digits")
    return {
        "key": code, "code": code.upper(), "name": name, "search": name.lower(),
        "flag": flag_id if has_flag else None, "coin": has_flag and str(flag_id).startswith("crypto-"),
        "small": small,
        "symbol": symbol, "value": fmt_value(rate), "rate": repr(rate),
        "digits": digits if isinstance(digits, int) else None, "old": old.get(code),
    }


def _markets(epic: dict[str, Any], outage_s: float = OUTAGE_S) -> list[dict[str, Any]]:
    detail = [m for m in epic.get("markets_detail") or [] if isinstance(m, dict)]
    used_volume = sum(_num(m.get("volume_usd")) or 0.0 for m in detail if m.get("used"))
    rows = []
    for m in detail:
        mid = str(m.get("id") or "")
        venue, _, pair = mid.partition(":")
        reason = m.get("reason")
        volume = _num(m.get("volume_usd"))
        share = None
        if m.get("used") and volume is not None and used_volume > 0:
            share = round(volume / used_volume * 100)
        spread = _num(m.get("spread"))
        # A file from before `out_s` existed: count the market as out for long.
        out_s = _num(m.get("out_s"))
        brief = not m.get("used") and out_s is not None and out_s < outage_s
        if m.get("used"):
            state, word = "healthy", "Trading"
            sub = "XMR via the exchange" if m.get("note") == "xmr_via_leg" else ""
        elif brief:
            state, word, sub = "healthy", "Trading", f"Not in the price for {fmt_age(out_s)}"
        elif isinstance(reason, str) and reason in REASONS:
            state, word, sub = "degraded", "Left out", REASONS[reason]
        else:
            state, word, sub = "down", "No answer", ""
        rows.append({
            "pair": (pair or mid).replace("_", "/"), "venue": SOURCES.get(venue, (venue, ""))[0],
            "price": fmt_epic(_num(m.get("usd"))),
            "volume": "–" if volume is None else f"${volume:,.0f}",
            "share": share,
            "spread": "–" if spread is None else f"{abs(spread) * 100:.2f}%",
            "spread_off": reason == "spread" and not brief,
            "trade": "–" if m.get("age_s") is None else ago(_num(m.get("age_s"))),
            "trade_off": reason == "no_trade" and not brief,
            "state": state, "word": word, "sub": sub,
        })
    return rows


def _coins(health: dict[str, Any], rates: dict[str, float], cur: dict[str, dict[str, Any]],
           cfg: RatesConfig | None) -> list[dict[str, Any]]:
    majors = health.get("majors") or {}
    epic_usd = _num((health.get("epic") or {}).get("usd"))
    listed: dict[str, int] = {}
    if cfg is not None:
        s = cfg.sources
        for lst in (s.coinbase.products, s.kraken.pairs, s.bitstamp.pairs):
            for coin in lst:
                listed[coin.upper()] = listed.get(coin.upper(), 0) + 1
        coins = sorted(listed)
    else:
        coins = sorted(set(CRYPTO) | {str(k).upper() for k in majors})
    rows = []
    for coin in coins:
        m = majors.get(coin) if isinstance(majors.get(coin), dict) else None
        usd = _num((m or {}).get("usd"))
        venues = int(_num((m or {}).get("venues")) or 0)
        n = listed.get(coin)
        if m is None or venues == 0:
            state, word = "down", "No price"
        elif n is not None and venues < min(n, 2):
            state, word = "degraded", "Fewer venues"
        else:
            state, word = "healthy", "Live"
        c = cur.get(coin.lower()) or {}
        flag_id = c.get("flag")
        rows.append({
            "code": coin, "name": str((c.get("names") or {}).get("en") or coin),
            "flag": flag_id if isinstance(flag_id, str) and flag_id in flag_files() else None,
            "buys": fmt_value(rates.get(coin.lower())),
            "in_epic": fmt_value(usd / epic_usd if usd is not None and epic_usd else None),
            "usd": fmt_price(usd), "venues": venues, "listed": n,
            "state": state, "word": word,
        })
    return rows


def _sources(health: dict[str, Any], cfg: RatesConfig | None, outage_s: float = OUTAGE_S) -> list[dict[str, Any]]:
    epic = health.get("epic") or {}
    fx_sources = (health.get("fx") or {}).get("sources") or {}
    gap = epic.get("coingecko") or {}
    rows = []
    for s in health.get("sources") or []:
        if not isinstance(s, dict) or s.get("kind") == "meta":
            continue
        sid = str(s.get("id") or "")
        name, role = SOURCES.get(sid, (sid, str(s.get("kind") or "")))
        covers, off = "–", False
        if sid == "nonkyc":
            covers = _plural(len(epic.get("markets_detail") or []), "market", "markets")
        elif sid in ("coinbase", "kraken", "bitstamp") and cfg is not None:
            src = cfg.sources
            lst = {"coinbase": src.coinbase.products, "kraken": src.kraken.pairs, "bitstamp": src.bitstamp.pairs}[sid]
            covers = _plural(len(lst), "coin", "coins")
        elif sid == "coingecko" and _num(gap.get("gap")) is not None:
            g = abs(_num(gap.get("gap")) or 0.0)
            covers, off = f"{g * 100:.1f}% apart", g > 0.05
        elif sid in ("frankfurter", "ecb", "nbp"):
            n = _num(fx_sources.get(sid))
            if n is not None:
                covers = _plural(int(n), "currency", "currencies")
            elif sid != "frankfurter":
                covers = "Check only"
        # A missed answer or two is normal; a source counts as failing once it has failed
        # for `outage_s` without an answer in between (never answered: at once).
        failing_s = _num(s.get("failing_s"))
        ok = bool(s.get("ok")) or (s.get("last_ok") is not None and failing_s is not None and failing_s < outage_s)
        why = ""
        if not ok:
            why = error_word(s.get("last_error"))
            until = _time(s.get("backoff_until"))
            if until:
                why += f", paused until {until['text']}"
        rows.append({
            "id": sid, "name": name, "role": role, "covers": covers, "off": off,
            "last": ago(_num(s.get("age_s"))) if s.get("last_ok") else "never",
            "ok": ok, "why": why,
        })
    return rows


def _hero(health: dict[str, Any], age: float | None, markets: list[dict[str, Any]],
          sources: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    epic = health.get("epic") or {}
    status = epic.get("status") if epic.get("usd") is not None else None
    n = len(markets)
    used = sum(1 for m in markets if m["state"] == "healthy")
    failing = [s["name"] for s in sources if not s["ok"]]
    if age is None or age >= FRESH_S:
        tone, dot = "bad", "down"
        second = "The rates have stopped updating. " + (
            "The last update time is unknown." if age is None else f"The last update was {ago(age)}.")
    elif status not in ("ok", "degraded", "stale"):
        tone, dot = "info", "unknown"
        second = "There is no EPIC price yet. No market has given a price."
    elif status == "stale":
        priced = _ts(epic.get("as_of"))
        since = fmt_age(None if priced is None else (now - priced).total_seconds())
        tone, dot = "bad", "down"
        second = f"No market has given a price for {since}. The last price is shown."
    else:
        tone, dot = ("ok", "healthy") if status == "ok" else ("warn", "degraded")
        if epic.get("held"):
            second = "A large price move is waiting for confirmation."
        elif used and used == n:
            second = "Both markets are trading." if n == 2 else f"All {n} markets are trading."
        elif used:
            second = f"{used} of {n} markets {'is' if used == 1 else 'are'} trading."
        else:
            second = "No market is trading. The last price is shown."
        if status == "ok" and sources and not failing:
            second += f" All {len(sources)} sources answer."
    detail = ""
    if failing:
        detail = f"{failing[0]} is not answering." if len(failing) == 1 else f"{', '.join(failing)} are not answering."
    change = _num(epic.get("change_24h"))
    volume = _num(epic.get("volume_usd_24h"))
    return {
        "tone": tone, "second": second,
        "detail": detail, "dot": dot,
        "price": fmt_epic(_num(epic.get("usd"))), "priced_at": _time(epic.get("as_of")),
        "old": tone == "bad",
        "change": None if change is None else fmt_pct(change),
        "volume": "–" if volume is None else f"${volume:,.0f}",
        "used": used, "markets": n,
        "answering": len(sources) - len(failing), "sources": len(sources),
        "age": ago(age), "as_of": _time(health.get("as_of"), seconds=True),
    }


def _ranges(hist: dict[str, Any] | None, wanted: str | None) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    series = (hist or {}).get("series") or {}
    ok = {key for key, _, _ in RANGES if usable(series.get(key))}
    chosen = wanted if wanted in ok else next(
        (k for k in DEFAULT_RANGES if k in ok), next((k for k, _, _ in RANGES if k in ok), None))
    items = [{"key": k, "label": label, "usable": k in ok, "current": k == chosen} for k, label, _ in RANGES]
    if chosen is None:
        return [], None
    words = next(w for k, _, w in RANGES if k == chosen)
    return items, chart(series.get(chosen), words, whole=chosen == "all")


def view(out: Path, now: datetime, cfg: RatesConfig | None = None, range_: str | None = None) -> dict[str, Any]:
    """Everything the Market page shows, from the collector's output directory.

    `cfg` is the rates config, for the coin lists of the exchanges and the age of an old FX
    rate; without it the venue counts have no denominator. `range_` is the chart range asked
    for in the URL; an unknown or unusable one falls back to the default."""
    health = read_health(out)
    base: dict[str, Any] = {"available": health is not None, "signed": is_signed(out / "latest.json"),
                            "credits": CREDITS}
    if health is None:
        return base
    latest = read_payload(out / "latest.json") or {}
    hist = read_payload(out / "history" / "usd.json")
    cur_list = (read_payload(out / "currencies.json") or {}).get("currencies") or []
    cur = {str(c.get("code") or "").lower(): c for c in cur_list if isinstance(c, dict)}
    rates = {str(k).lower(): v for k, v in (latest.get("rates") or {}).items() if _num(v) is not None}
    fxh = health.get("fx") or {}
    old = {str(k).lower(): int(v) for k, v in (fxh.get("old") or {}).items() if _num(v) is not None}

    as_of = _ts(health.get("as_of"))
    age = None if as_of is None else (now - as_of).total_seconds()
    epic = health.get("epic") or {}
    outage_s = cfg.epic.rules.outage_s if cfg is not None else OUTAGE_S
    markets = _markets(epic, outage_s)
    sources = _sources(health, cfg, outage_s)
    ranges, plot = _ranges(hist, range_)

    def cells(entries: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
        return [_cell(c, float(rates[str(c.get("code")).lower()]), old) for c in entries]

    with_rate = [c for c in cur.values() if c.get("code") and str(c["code"]).lower() in rates]
    ranked = sorted((c for c in with_rate if isinstance(c.get("popular"), int)), key=lambda c: c["popular"])
    fiat = [c for c in ranked if c.get("kind") == "fiat"]
    crypto = [c for c in ranked if c.get("kind") == "crypto"]
    everything = sorted((c for c in with_rate if c.get("kind") != "crypto"), key=lambda c: str(c["code"]).lower())

    fx_date = _ts(f"{fxh.get('date')}T00:00:00Z") if isinstance(fxh.get("date"), str) else None
    failing = sum(1 for s in sources if not s["ok"])
    n_old = sum(1 for code in old if code in rates)
    return base | {
        "hero": _hero(health, age, markets, sources, now),
        "world": cells(fiat[:6] + crypto[:2]),
        "ranges": ranges, "chart": plot,
        "markets": markets,
        "coins": _coins(health, rates, cur, cfg),
        "sources": sources, "failing": failing,
        "popular": cells(fiat), "all": cells(everything),
        "fx_date": None if fx_date is None else fmt_date(fx_date),
        "old_count": n_old,
        "old_note": "" if not n_old else (
            f"older than {cfg.fx.age_note_days} days" if cfg is not None else
            ("older rate" if n_old == 1 else "older rates")),
    }


def price_line(out: Path) -> dict[str, Any] | None:
    """The board's compact price: None when there is no price worth showing. The same
    four-decimal EPIC format as the Market page, so both show the same number."""
    health = read_health(out)
    epic = (health or {}).get("epic") or {}
    if epic.get("usd") is None:
        return None
    return {"price": fmt_epic(epic["usd"]), "status": epic.get("status") or "ok",
            "change": fmt_pct(epic.get("change_24h")) if epic.get("change_24h") is not None else None,
            "up": (epic.get("change_24h") or 0) >= 0}
