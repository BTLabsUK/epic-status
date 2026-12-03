"""Merge the FX sources into one rate per currency (units per 1 USD). Pure.

Per currency: Frankfurter when its answer is fresh and within 2 % of the central bank's
own figure (ECB first, else NBP); otherwise the central bank's figure. A currency only
one source has is jump-guarded: a move over 20 % from the served rate waits until a
later table repeats it. Pegged currencies follow their anchor; KPW and VED get no rate.
With no source at all a currency keeps its last served rate and date, so its age grows.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Any

from .config import Fx
from .sources import Quote


@dataclass(frozen=True)
class FxRate:
    rate: float      # units per 1 USD
    day: date
    source: str      # frankfurter | ecb | nbp | peg | last


@dataclass(frozen=True)
class FxResult:
    rates: dict[str, FxRate]
    pending: dict[str, FxRate]   # single-source jumps waiting for a later table
    notes: dict[str, str]        # code -> why it differs from the plain choice


def to_json(rates: dict[str, FxRate]) -> dict[str, Any]:
    return {k: [v.rate, v.day.isoformat(), v.source] for k, v in rates.items()}


def from_json(d: dict[str, Any] | None) -> dict[str, FxRate]:
    return {k: FxRate(float(v[0]), date.fromisoformat(v[1]), str(v[2])) for k, v in (d or {}).items()}


def merge(
    codes: list[str],
    frankfurter: dict[str, Quote] | None,
    ecb: dict[str, Quote] | None,
    nbp: dict[str, Quote] | None,
    previous: dict[str, FxRate],
    pending: dict[str, FxRate],
    cfg: Fx,
    today: date,
) -> FxResult:
    """`codes`: the fiat and metal codes that may be served (upper case). `frankfurter`
    is None when its last answer is not fresh."""
    out: dict[str, FxRate] = {}
    new_pending: dict[str, FxRate] = {}
    notes: dict[str, str] = {}
    no_rate = set(cfg.no_rate)
    for code in codes:
        if code in no_rate or code in cfg.pegs:
            continue
        if code == "USD":
            continue
        f = (frankfurter or {}).get(code)
        cb_name, cb = ("ecb", (ecb or {}).get(code))
        if cb is None:
            cb_name, cb = ("nbp", (nbp or {}).get(code))
        prev = previous.get(code)
        if f and cb:
            if abs(f.rate / cb.rate - 1) <= cfg.agree:
                out[code] = FxRate(f.rate, f.day, "frankfurter")
            else:
                out[code] = FxRate(cb.rate, cb.day, cb_name)
                notes[code] = f"frankfurter off {f.rate / cb.rate - 1:+.1%} from {cb_name}"
            continue
        single = FxRate(f.rate, f.day, "frankfurter") if f else (FxRate(cb.rate, cb.day, cb_name) if cb else None)
        if single is None:
            if prev is not None:
                out[code] = FxRate(prev.rate, prev.day, "last")
            continue
        if prev is None or abs(single.rate / prev.rate - 1) <= cfg.jump:
            out[code] = single
            continue
        held = pending.get(code)
        same_way = held is not None and (held.rate > prev.rate) == (single.rate > prev.rate) \
            and abs(held.rate / prev.rate - 1) > cfg.jump
        if held is not None and same_way and single.day > held.day:
            out[code] = single
            notes[code] = "jump confirmed by a later table"
        else:
            out[code] = FxRate(prev.rate, prev.day, prev.source if prev.source != "last" else "last")
            new_pending[code] = held if (held is not None and same_way and single.day <= held.day) else single
            notes[code] = f"jump {single.rate / prev.rate - 1:+.1%} held"
    out["USD"] = FxRate(1.0, fx_date(out) or today, "peg")
    for code, peg in cfg.pegs.items():
        if code in no_rate:
            continue
        anchor = out.get(peg.anchor)
        if anchor is not None:
            out[code] = FxRate(anchor.rate * peg.factor, anchor.day, "peg")
    return FxResult(out, new_pending, notes)


def fx_date(rates: dict[str, FxRate]) -> date | None:
    days = Counter(r.day for r in rates.values())
    return days.most_common(1)[0][0] if days else None
