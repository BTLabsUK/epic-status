"""The EPIC/USD rules: per market, across markets, and over time."""

from __future__ import annotations

from datetime import timedelta

import pytest

from epic_status.rates.aggregate import (
    Combined,
    EpicState,
    Verdict,
    capped_weights,
    combine,
    evaluate,
    majors_median,
    step,
)
from epic_status.rates.config import Market, RatesConfig, Rules
from epic_status.rates.sources import Ticker

from .conftest import NOW

USDT = Market(id="x:EPIC_USDT", venue="x", symbol="EPIC_USDT", quote="USDT")
XMR = Market(id="x:EPIC_XMR", venue="x", symbol="EPIC_XMR", quote="XMR", via="x:XMR_USDT")
USD = Market(id="y:EPIC_USD", venue="y", symbol="EPIC_USD", quote="USD")


def tick(last: float, *, bid: float | None = None, ask: float | None = None, age_s: float = 60,
         volume: float = 10_000, active: bool = True) -> Ticker:
    return Ticker(symbol="S", last=last, bid=bid, ask=ask, last_trade_at=NOW - timedelta(seconds=age_s),
                  base_volume=volume, active=active)


@pytest.fixture
def rules(cfg: RatesConfig) -> Rules:
    return cfg.epic.rules


def ok(id_: str, usd: float, vol: float = 10_000.0) -> Verdict:
    return Verdict(id_, usd, vol, None)


# ---------------------------------------------------------------------------- one market

def test_last_trade_clamped_to_book(rules: Rules) -> None:
    v = evaluate(USD, tick(1.2, bid=0.99, ask=1.01), {}, {}, NOW, rules)
    assert v.reason is None and v.usd == 1.01
    v = evaluate(USD, tick(0.9, bid=0.99, ask=1.01), {}, {}, NOW, rules)
    assert v.usd == 0.99


def test_old_trade_uses_mid(rules: Rules) -> None:
    v = evaluate(USD, tick(1.5, bid=0.98, ask=1.02, age_s=3600), {}, {}, NOW, rules)
    assert v.reason is None and v.usd == pytest.approx(1.0)
    v = evaluate(USD, tick(1.5, age_s=3600), {}, {}, NOW, rules)
    assert v.reason == "no_book"


def test_frozen_market_dropped(rules: Rules) -> None:
    v = evaluate(USD, tick(1.0, bid=0.99, ask=1.01, age_s=6 * 3600 + 1), {}, {}, NOW, rules)
    assert v.reason == "no_trade" and v.usd is None
    assert evaluate(USD, tick(1.0, bid=0.99, ask=1.01, age_s=6 * 3600 - 1), {}, {}, NOW, rules).reason is None


def test_inactive_wide_crossed_thin(rules: Rules) -> None:
    assert evaluate(USD, tick(1.0, active=False), {}, {}, NOW, rules).reason == "inactive"
    assert evaluate(USD, tick(1.0, bid=0.9, ask=1.1), {}, {}, NOW, rules).reason == "spread"
    assert evaluate(USD, tick(1.0, bid=1.1, ask=0.9), {}, {}, NOW, rules).reason == "crossed_book"
    thin = evaluate(USD, tick(1.0, volume=499), {}, {}, NOW, rules)
    assert thin.reason == "volume" and thin.volume_usd == pytest.approx(499)
    assert evaluate(USD, None, {}, {}, NOW, rules, "HTTP 503").reason == "HTTP 503"


def test_usdt_counts_as_usd_unless_off_peg(rules: Rules) -> None:
    assert evaluate(USDT, tick(1.0), {}, {"USDT": 0.997}, NOW, rules).usd == 1.0
    assert evaluate(USDT, tick(1.0), {}, {"USDT": 0.99}, NOW, rules).usd == pytest.approx(0.99)
    assert evaluate(USDT, tick(1.0), {}, {}, NOW, rules).usd == 1.0


def test_xmr_pair_converts_with_the_majors(rules: Rules) -> None:
    legs = {"x:XMR_USDT": tick(380.0)}
    v = evaluate(XMR, tick(0.0025), legs, {"XMR": 400.0}, NOW, rules)
    assert v.reason is None and v.note is None and v.usd == pytest.approx(1.0)


def test_xmr_leg_far_off_the_majors_keeps_the_pair(rules: Rules) -> None:
    """The venue's thin XMR/USDT book wanders; it no longer decides whether the pair counts."""
    for leg in (416.0, 360.0, 500.0):
        v = evaluate(XMR, tick(0.0025), {"x:XMR_USDT": tick(leg)}, {"XMR": 400.0}, NOW, rules)
        assert v.reason is None and v.usd == pytest.approx(1.0)
    # No leg at all: the majors are enough.
    assert evaluate(XMR, tick(0.0025), {}, {"XMR": 400.0}, NOW, rules).reason is None


def test_xmr_leg_is_the_fallback_without_the_majors(rules: Rules) -> None:
    v = evaluate(XMR, tick(0.0025), {"x:XMR_USDT": tick(400.0)}, {}, NOW, rules)
    assert v.reason is None and v.note == "xmr_via_leg" and v.usd == pytest.approx(1.0)
    assert evaluate(XMR, tick(0.0025), {}, {}, NOW, rules).reason == "xmr_leg_invalid"
    stale_leg = {"x:XMR_USDT": tick(400.0, age_s=rules.max_trade_age_s + 1)}
    assert evaluate(XMR, tick(0.0025), stale_leg, {}, NOW, rules).reason == "xmr_leg_invalid"


# ---------------------------------------------------------------------------- across markets

def test_5x_mad_outlier_dropped(rules: Rules) -> None:
    c = combine([ok("a", 1.00), ok("b", 1.01), ok("c", 0.99), ok("d", 1.5)], rules)
    by = {v.id: v for v in c.verdicts}
    assert by["d"].reason == "outlier" and not by["d"].used
    assert c.markets == 3 and c.usd == pytest.approx(1.0) and not c.degraded


def test_outlier_floor_is_10_percent(rules: Rules) -> None:
    # MAD is tiny here; 5 x MAD alone would drop the 1.05 market, the 10 % floor keeps it.
    c = combine([ok("a", 1.0), ok("b", 1.0), ok("c", 1.0), ok("d", 1.05)], rules)
    assert c.markets == 4


def test_two_markets_split_takes_the_larger(rules: Rules) -> None:
    c = combine([ok("a", 1.0, vol=5000), ok("b", 1.2, vol=9000)], rules)
    by = {v.id: v for v in c.verdicts}
    assert c.usd == 1.2 and c.markets == 1 and c.degraded
    assert by["a"].reason == "split"


def test_two_markets_close_are_volume_weighted(rules: Rules) -> None:
    c = combine([ok("a", 1.0, vol=1000), ok("b", 1.05, vol=3000)], rules)
    assert c.usd == pytest.approx(1.0375) and c.markets == 2 and not c.degraded
    assert c.spread == pytest.approx(0.05)


def test_one_market_is_degraded(rules: Rules) -> None:
    c = combine([ok("a", 1.0), Verdict("b", None, None, "no_trade")], rules)
    assert c.usd == 1.0 and c.degraded
    assert combine([Verdict("b", None, None, "no_trade")], rules).usd is None


def test_weight_cap_60_percent() -> None:
    w = capped_weights([90.0, 5.0, 5.0], 0.6)
    assert w == pytest.approx([0.6, 0.2, 0.2])
    assert sum(capped_weights([1.0, 2.0, 3.0, 100.0], 0.6)) == pytest.approx(1.0)
    assert capped_weights([0.0, 0.0], 0.6) == [0.5, 0.5]


def test_cap_applies_with_three_markets(rules: Rules) -> None:
    c = combine([ok("a", 1.0, vol=90), ok("b", 1.05, vol=5), ok("c", 1.05, vol=5)], rules)
    assert c.usd == pytest.approx(0.6 * 1.0 + 0.4 * 1.05)


def test_majors_median() -> None:
    m = majors_median({"cb": {"BTC": 100.0}, "kr": {"BTC": 102.0, "XMR": 400.0}, "bs": {"BTC": 101.0}})
    assert m == {"BTC": (101.0, 3), "XMR": (400.0, 1)}


# ---------------------------------------------------------------------------- over time

def comb(usd: float | None, degraded: bool = False) -> Combined:
    return Combined(usd, 10_000.0 if usd else 0.0, 2 if usd else 0, degraded, (), None)


def run(state: EpicState, prices: list[float | None], rules: Rules, t0: float = 1_000_000.0,
        every: float = 60.0) -> tuple[list[tuple[float | None, str]], EpicState]:
    out = []
    for i, p in enumerate(prices):
        pub, state = step(state, comb(p), t0 + i * every, rules)
        out.append((pub.usd, pub.status))
    return out, state


def test_published_is_median_of_last_5(rules: Rules) -> None:
    out, state = run(EpicState(), [1.0, 1.1, 0.9, 1.2, 1.05, 1.3], rules)
    assert out[0] == (1.0, "ok")
    assert out[4][0] == pytest.approx(1.05)
    assert out[5][0] == pytest.approx(1.1)          # median of 1.1, 0.9, 1.2, 1.05, 1.3
    assert len(state.window) == 5


def test_jump_guard_holds_until_3_runs(rules: Rules) -> None:
    out, state = run(EpicState(), [1.0, 1.4, 1.4], rules)
    assert out[1] == (1.0, "ok") and out[2] == (1.0, "ok")     # held, not a warning
    out2, state = run(state, [1.4], rules, t0=1_000_180.0)
    assert out2[0] == (pytest.approx(1.4), "ok")
    assert state.pending == []


def test_jump_guard_resets_on_a_normal_run(rules: Rules) -> None:
    out, state = run(EpicState(), [1.0, 1.4, 1.02, 1.4, 1.4], rules)
    assert [u for u, _ in out] == [1.0, 1.0, pytest.approx(1.01), pytest.approx(1.01), pytest.approx(1.01)]
    assert len(state.pending) == 2


def test_jump_guard_held_flag(rules: Rules) -> None:
    _, state = run(EpicState(), [1.0], rules)
    pub, _ = step(state, comb(2.0), 1_000_060.0, rules)
    assert pub.held and pub.usd == 1.0


def test_no_market_keeps_last_then_stale(rules: Rules) -> None:
    _, state = run(EpicState(), [1.0], rules)
    pub, state = step(state, comb(None), 1_000_000.0 + 600, rules)
    assert (pub.usd, pub.status, pub.markets) == (1.0, "ok", 0)   # a short break: no warning
    pub, state = step(state, comb(None), 1_000_000.0 + 1801, rules)
    assert (pub.usd, pub.status) == (1.0, "stale")
    assert pub.as_of == 1_000_000.0
    pub, _ = step(EpicState(), comb(None), 5.0, rules)
    assert (pub.usd, pub.status) == (None, "stale")


def test_degraded_only_after_the_outage_threshold(rules: Rules) -> None:
    t0 = 1_000_000.0
    _, state = run(EpicState(), [1.0], rules, t0=t0)
    statuses = []
    for i in range(1, 33):                       # one market from minute 1 to minute 32
        pub, state = step(state, comb(1.0, degraded=True), t0 + i * 60, rules)
        statuses.append(pub.status)
    assert rules.outage_s == 1800
    assert set(statuses[:30]) == {"ok"} and statuses[30:] == ["degraded", "degraded"]   # from 30 min on
    pub, state = step(state, comb(1.0), t0 + 33 * 60, rules)    # both back: ok at once
    assert pub.status == "ok" and state.short_since is None
    pub, state = step(state, comb(1.0, degraded=True), t0 + 34 * 60, rules)  # a new break starts over
    assert pub.status == "ok"


def test_markets_carry_their_time_out_of_the_price(rules: Rules) -> None:
    def verdicts(b_used: bool) -> Combined:
        return Combined(1.0, 10_000.0, 1 + b_used, not b_used, (
            Verdict("a", 1.0, 9000.0, None, used=True),
            Verdict("b", 1.0 if b_used else None, 1000.0, None if b_used else "spread", used=b_used)), None)
    pub, state = step(EpicState(), verdicts(False), 1000.0, rules)
    assert pub.out_s == {"b": 0.0}
    pub, state = step(state, verdicts(False), 1600.0, rules)
    assert pub.out_s == {"b": 600.0}
    pub, state = step(state, verdicts(True), 1660.0, rules)
    assert pub.out_s == {} and state.out_since == {}
    again = EpicState.from_json(state.to_json())
    assert again.short_since is None and again.out_since == {}
    assert EpicState.from_json({"window": [], "published": 1.0}).out_since == {}   # an older state


def test_old_results_leave_the_window(rules: Rules) -> None:
    _, state = run(EpicState(), [2.0, 2.0, 2.0], rules)
    pub, state = step(state, comb(1.9), 1_000_000.0 + 2000, rules)
    assert pub.usd == 1.9 and len(state.window) == 1


def test_state_round_trips(rules: Rules) -> None:
    _, state = run(EpicState(), [1.0, 1.4], rules)
    again = EpicState.from_json(state.to_json())
    assert again == state
    assert EpicState.from_json(None) == EpicState()

