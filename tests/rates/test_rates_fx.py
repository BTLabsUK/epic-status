"""The FX merge: agreement check, fallbacks, pegs, no-rate codes, the jump guard."""

from __future__ import annotations

from datetime import date

import pytest

from epic_status.rates import fx
from epic_status.rates.config import Fx, RatesConfig
from epic_status.rates.fx import FxRate
from epic_status.rates.sources import Quote

D1, D2, D3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)


@pytest.fixture
def c(cfg: RatesConfig) -> Fx:
    return cfg.fx


def q(rate: float, day: date = D2) -> Quote:
    return Quote(rate, day)


def merge(c: Fx, codes: list[str], ff: dict[str, Quote] | None = None, ecb: dict[str, Quote] | None = None,
          nbp: dict[str, Quote] | None = None, prev: dict[str, FxRate] | None = None,
          pending: dict[str, FxRate] | None = None) -> fx.FxResult:
    return fx.merge(codes, ff, ecb, nbp, prev or {}, pending or {}, c, D3)


def test_frankfurter_used_when_it_agrees(c: Fx) -> None:
    r = merge(c, ["EUR"], ff={"EUR": q(0.92, D3)}, ecb={"EUR": q(0.93)})
    assert r.rates["EUR"] == FxRate(0.92, D3, "frankfurter")
    assert not r.notes


def test_central_bank_wins_when_frankfurter_is_off_by_more_than_2_percent(c: Fx) -> None:
    r = merge(c, ["EUR", "THB"], ff={"EUR": q(0.96), "THB": q(36.0)}, ecb={"EUR": q(0.93)},
              nbp={"THB": q(34.0)})
    assert r.rates["EUR"] == FxRate(0.93, D2, "ecb")
    assert r.rates["THB"] == FxRate(34.0, D2, "nbp")
    assert "frankfurter off" in r.notes["EUR"]


def test_ecb_before_nbp_as_the_check(c: Fx) -> None:
    r = merge(c, ["GBP"], ff={"GBP": q(0.80)}, ecb={"GBP": q(0.79)}, nbp={"GBP": q(0.70)})
    assert r.rates["GBP"].source == "frankfurter"


def test_single_source_fallbacks(c: Fx) -> None:
    r = merge(c, ["EUR", "XOF", "MNT"], ff=None, ecb={"EUR": q(0.93)}, nbp={"MNT": q(3400.0)})
    assert r.rates["EUR"].source == "ecb" and r.rates["MNT"].source == "nbp"
    assert "XOF" not in r.rates


def test_no_source_keeps_last_with_its_date(c: Fx) -> None:
    prev = {"ARS": FxRate(1000.0, D1, "frankfurter")}
    r = merge(c, ["ARS"], prev=prev)
    assert r.rates["ARS"] == FxRate(1000.0, D1, "last")


def test_pegs_and_no_rate(c: Fx) -> None:
    r = merge(c, ["GBP", "FKP", "BMD", "KYD", "KPW", "VED", "INR", "BTN"],
              ff={"GBP": q(0.8), "INR": q(84.0), "KPW": q(900.0), "VED": q(40.0), "FKP": q(0.9)},
              ecb={"GBP": q(0.8)})
    assert r.rates["FKP"] == FxRate(0.8, D2, "peg")
    assert r.rates["BTN"].rate == 84.0
    assert r.rates["BMD"].rate == 1.0 and r.rates["USD"].rate == 1.0
    assert r.rates["KYD"].rate == pytest.approx(0.833333)
    assert "KPW" not in r.rates and "VED" not in r.rates


def test_single_source_jump_over_20_percent_is_held(c: Fx) -> None:
    prev = {"NGN": FxRate(1500.0, D1, "frankfurter")}
    r = merge(c, ["NGN"], ff={"NGN": q(1900.0, D2)}, prev=prev)
    assert r.rates["NGN"] == FxRate(1500.0, D1, "frankfurter")
    assert r.pending["NGN"] == FxRate(1900.0, D2, "frankfurter")
    assert "held" in r.notes["NGN"]
    # The same table again does not confirm it.
    again = fx.merge(["NGN"], {"NGN": q(1900.0, D2)}, None, None, prev, r.pending, c, D3)
    assert again.rates["NGN"].rate == 1500.0 and "NGN" in again.pending
    # A later table moving the same way does.
    later = fx.merge(["NGN"], {"NGN": q(1950.0, D3)}, None, None, prev, again.pending, c, D3)
    assert later.rates["NGN"] == FxRate(1950.0, D3, "frankfurter")
    assert later.pending == {}


def test_jump_back_clears_pending(c: Fx) -> None:
    prev = {"NGN": FxRate(1500.0, D1, "frankfurter")}
    pending = {"NGN": FxRate(1900.0, D2, "frankfurter")}
    r = fx.merge(["NGN"], {"NGN": q(1510.0, D3)}, None, None, prev, pending, c, D3)
    assert r.rates["NGN"].rate == 1510.0 and r.pending == {}


def test_two_agreeing_sources_skip_the_jump_guard(c: Fx) -> None:
    prev = {"ARS": FxRate(1000.0, D1, "frankfurter")}
    r = merge(c, ["ARS"], ff={"ARS": q(1300.0)}, nbp={"ARS": q(1290.0)}, prev=prev)
    assert r.rates["ARS"].rate == 1300.0


def test_fx_date_is_the_most_common_day() -> None:
    rates = {"A": FxRate(1, D2, "x"), "B": FxRate(1, D2, "x"), "C": FxRate(1, D1, "x")}
    assert fx.fx_date(rates) == D2
    assert fx.fx_date({}) is None


def test_json_round_trip() -> None:
    rates = {"EUR": FxRate(0.93, D2, "ecb")}
    assert fx.from_json(fx.to_json(rates)) == rates
    assert fx.from_json(None) == {}
