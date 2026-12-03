"""EPIC/USD from the whitelisted markets: the documented algorithm (docs/rates.md), as pure functions.

Per market (`evaluate`): the price is the last trade clamped to [bid, ask], or the mid
when the last trade is older than 15 min. A market is dropped when inactive or paused,
when its spread is over 10 %, its last trade over 6 h old, or its 24 h volume under
$500. USDT counts as USD unless it is more than 0.5 % off; an XMR pair converts with the
majors' XMR/USD, or with the venue's own XMR/USDT when the majors have no XMR price.

Across markets (`combine`): with 3 or more, drop those beyond max(5 x MAD, 10 %) from
the median; with exactly 2 more than 10 % apart, use the one with more volume and mark
the result degraded. Then a volume-weighted average, one market capped at 60 % of the
weight when 3 or more remain.

Over time (`step`): a move of more than 25 % from the published price must hold for 3
runs in a row; the published price is the median of the last 5 results; with no valid
market the last price stays, and is stale after 30 min.

Warnings are for outages, not for a minute's wobble: the status is `degraded` only once the
price has rested on fewer markets (or on two that disagree) for `outage_s` (30 min) in a row,
and each market carries how long it has been out of the price, so the page can do the same.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .config import Market, Rules
from .sources import Ticker


@dataclass(frozen=True)
class Verdict:
    """One market's outcome in one run."""

    id: str
    usd: float | None
    volume_usd: float | None
    reason: str | None          # None: accepted
    note: str | None = None     # accepted with a remark, e.g. "xmr_via_leg"
    spread: float | None = None
    age_s: float | None = None
    used: bool = False


@dataclass(frozen=True)
class Combined:
    usd: float | None
    volume_usd: float
    markets: int
    degraded: bool
    verdicts: tuple[Verdict, ...]
    spread: float | None        # (max - min) / min across the markets used


def _quote_price(t: Ticker, now: datetime, rules: Rules) -> tuple[float | None, str | None, float | None, float | None]:
    """(price in the quote asset, reject reason, spread, last trade age)."""
    if not t.active:
        return None, "inactive", None, None
    age = (now - t.last_trade_at).total_seconds() if t.last_trade_at else None
    spread = None
    if t.bid and t.ask:
        if t.ask < t.bid:
            return None, "crossed_book", None, age
        mid = (t.bid + t.ask) / 2
        spread = (t.ask - t.bid) / mid
        if spread > rules.max_spread:
            return None, "spread", spread, age
    if age is None or age > rules.max_trade_age_s:
        return None, "no_trade", spread, age
    if age <= rules.fresh_trade_s:
        price = t.last
        if t.bid and t.ask:
            price = min(max(price, t.bid), t.ask)
    elif t.bid and t.ask:
        price = (t.bid + t.ask) / 2
    else:
        return None, "no_book", spread, age
    return price, None, spread, age


def usdt_factor(majors: dict[str, float], rules: Rules) -> float:
    """What one USDT is worth in USD: 1 unless the majors say it is off by more than the
    tolerance."""
    usdt = majors.get("USDT")
    if usdt is None or abs(usdt - 1) <= rules.usdt_peg_tolerance:
        return 1.0
    return usdt


def evaluate(
    market: Market,
    ticker: Ticker | None,
    legs: dict[str, Ticker],
    majors: dict[str, float],
    now: datetime,
    rules: Rules,
    fetch_error: str | None = None,
) -> Verdict:
    if ticker is None:
        return Verdict(market.id, None, None, fetch_error or "no_data")
    price, reason, spread, age = _quote_price(ticker, now, rules)
    if price is None:
        return Verdict(market.id, None, None, reason, spread=spread, age_s=age)
    note = None
    if market.quote == "USD":
        usd = price
    elif market.quote == "USDT":
        usd = price * usdt_factor(majors, rules)
    elif market.quote == "XMR":
        # The majors' XMR/USD is the robust price. The venue's thin XMR/USDT book wanders a few
        # percent from it all the time; it is only the fallback when the majors have no XMR.
        xmr_usd = majors.get("XMR")
        if xmr_usd is None:
            leg = legs.get(market.via or "")
            leg_price = _quote_price(leg, now, rules)[0] if leg else None
            if leg_price is None:
                return Verdict(market.id, None, None, "xmr_leg_invalid", spread=spread, age_s=age)
            xmr_usd = leg_price * usdt_factor(majors, rules)
            note = "xmr_via_leg"
        usd = price * xmr_usd
    else:
        return Verdict(market.id, None, None, "unknown_quote", spread=spread, age_s=age)
    volume_usd = ticker.base_volume * usd
    if volume_usd < rules.min_volume_usd:
        return Verdict(market.id, usd, volume_usd, "volume", spread=spread, age_s=age)
    return Verdict(market.id, usd, volume_usd, None, note=note, spread=spread, age_s=age)


def capped_weights(volumes: list[float], cap: float) -> list[float]:
    """Volume weights summing to 1 with none above `cap` (water-filling): a capped
    market's excess is shared among the others in proportion to their volume."""
    total = sum(volumes)
    n = len(volumes)
    if total <= 0:
        return [1 / n] * n
    if cap * n < 1:
        cap = 1 / n
    w = [v / total for v in volumes]
    fixed: set[int] = set()
    while True:
        over = [i for i in range(n) if i not in fixed and w[i] > cap + 1e-12]
        if not over:
            return w
        fixed.update(over)
        for i in over:
            w[i] = cap
        free = [i for i in range(n) if i not in fixed]
        rest = 1 - cap * len(fixed)
        free_total = sum(volumes[i] for i in free)
        for i in free:
            w[i] = rest * volumes[i] / free_total if free_total > 0 else rest / len(free)


def combine(verdicts: list[Verdict], rules: Rules) -> Combined:
    ok = [v for v in verdicts if v.reason is None and v.usd is not None]
    out: dict[str, Verdict] = {v.id: v for v in verdicts}
    degraded = False
    if len(ok) >= 3:
        prices = [v.usd for v in ok if v.usd is not None]
        med = statistics.median(prices)
        mad = statistics.median(abs(p - med) for p in prices)
        band = max(rules.outlier_mad * mad, rules.outlier_min * med)
        keep = []
        for v in ok:
            assert v.usd is not None
            if abs(v.usd - med) > band:
                out[v.id] = Verdict(v.id, v.usd, v.volume_usd, "outlier", spread=v.spread, age_s=v.age_s)
            else:
                keep.append(v)
        ok = keep
    if len(ok) == 2:
        a, b = ok
        assert a.usd is not None and b.usd is not None
        if abs(a.usd - b.usd) / min(a.usd, b.usd) > rules.split:
            big, small = (a, b) if (a.volume_usd or 0) >= (b.volume_usd or 0) else (b, a)
            out[small.id] = Verdict(small.id, small.usd, small.volume_usd, "split", spread=small.spread, age_s=small.age_s)
            ok = [big]
            degraded = True
    if not ok:
        return Combined(None, 0.0, 0, True, tuple(out.values()), None)
    vols = [v.volume_usd or 0.0 for v in ok]
    weights = capped_weights(vols, rules.max_weight) if len(ok) >= 3 else (
        [x / sum(vols) for x in vols] if sum(vols) > 0 else [1 / len(ok)] * len(ok))
    usd = sum(w * (v.usd or 0.0) for w, v in zip(weights, ok, strict=True))
    for v in ok:
        out[v.id] = Verdict(v.id, v.usd, v.volume_usd, None, note=v.note, spread=v.spread, age_s=v.age_s, used=True)
    prices = [v.usd for v in ok if v.usd is not None]
    return Combined(
        usd=usd, volume_usd=sum(vols), markets=len(ok), degraded=degraded or len(ok) < 2,
        verdicts=tuple(out.values()), spread=(max(prices) - min(prices)) / min(prices) if len(prices) > 1 else None,
    )


# ---------------------------------------------------------------------------- over time

@dataclass
class EpicState:
    """What `step` carries from run to run (stored as JSON)."""

    window: list[tuple[float, float]] = field(default_factory=list)   # (ts, raw usd)
    pending: list[tuple[float, float]] = field(default_factory=list)  # jumps not yet confirmed
    published: float | None = None
    last_good: float | None = None   # ts of the last run with a valid market
    markets: int = 0
    volume_usd: float = 0.0
    short_since: float | None = None  # ts since when the price has rested on too few markets
    out_since: dict[str, float] = field(default_factory=dict)  # market id: ts it left the price

    def to_json(self) -> dict[str, Any]:
        return {"window": self.window, "pending": self.pending, "published": self.published,
                "last_good": self.last_good, "markets": self.markets, "volume_usd": self.volume_usd,
                "short_since": self.short_since, "out_since": self.out_since}

    @classmethod
    def from_json(cls, d: dict[str, Any] | None) -> EpicState:
        if not d:
            return cls()
        return cls(
            window=[(float(t), float(p)) for t, p in d.get("window", [])],
            pending=[(float(t), float(p)) for t, p in d.get("pending", [])],
            published=d.get("published"), last_good=d.get("last_good"),
            markets=int(d.get("markets", 0)), volume_usd=float(d.get("volume_usd", 0.0)),
            short_since=d.get("short_since"),
            out_since={str(k): float(v) for k, v in (d.get("out_since") or {}).items()},
        )


@dataclass(frozen=True)
class Published:
    usd: float | None
    status: str          # ok | degraded | stale
    as_of: float | None  # ts of the last good run
    markets: int
    volume_usd: float
    held: bool           # a jump is waiting for confirmation
    out_s: dict[str, float] = field(default_factory=dict)  # market id: seconds out of the price


def step(state: EpicState, combined: Combined, now: float, rules: Rules) -> tuple[Published, EpicState]:
    s = EpicState(list(state.window), list(state.pending), state.published, state.last_good,
                  state.markets, state.volume_usd, state.short_since, dict(state.out_since))
    for v in combined.verdicts:
        if v.used:
            s.out_since.pop(v.id, None)
        else:
            s.out_since.setdefault(v.id, now)
    ids = {v.id for v in combined.verdicts}
    s.out_since = {k: t for k, t in s.out_since.items() if k in ids}
    out_s = {k: now - t for k, t in s.out_since.items()}
    raw = combined.usd
    if raw is None or combined.degraded:
        s.short_since = s.short_since if s.short_since is not None else now
    else:
        s.short_since = None
    status = "degraded" if s.short_since is not None and now - s.short_since >= rules.outage_s else "ok"
    if raw is None:
        s.pending = []
        stale = s.last_good is None or now - s.last_good > rules.stale_s
        return Published(s.published, "stale" if stale else status, s.last_good, 0,
                         0.0, False, out_s), s
    s.last_good = now
    s.markets, s.volume_usd = combined.markets, combined.volume_usd
    ref = s.published
    if ref is not None and abs(raw / ref - 1) > rules.jump:
        s.pending.append((now, raw))
        if len(s.pending) < rules.jump_runs:
            return Published(ref, status, now, combined.markets, combined.volume_usd, True, out_s), s
        s.window = s.pending[-rules.window:]
        s.pending = []
    else:
        s.pending = []
        s.window.append((now, raw))
    s.window = [(t, p) for t, p in s.window if now - t <= rules.window_max_age_s][-rules.window:]
    s.published = statistics.median(p for _, p in s.window)
    return Published(s.published, status, now, combined.markets, combined.volume_usd, False, out_s), s


def majors_median(by_venue: dict[str, dict[str, float]]) -> dict[str, tuple[float, int]]:
    """{asset: (median USD price across the venues that list it, how many)}."""
    assets: dict[str, list[float]] = {}
    for prices in by_venue.values():
        for asset, p in prices.items():
            assets.setdefault(asset, []).append(p)
    return {a: (statistics.median(ps), len(ps)) for a, ps in assets.items()}
