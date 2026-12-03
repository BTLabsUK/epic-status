"""The source parsers: each real answer parses, and anything off is a ParseError."""

from __future__ import annotations

import json
from datetime import date

import pytest

from epic_status.rates import sources
from epic_status.rates.config import RatesConfig
from epic_status.rates.sources import ParseError

from .conftest import fixture


def test_nonkyc_market() -> None:
    t = sources.nonkyc_market(fixture("nk_market_EPIC_USDT.json"), "EPIC_USDT")
    assert t.last == 0.98113
    assert (t.bid, t.ask) == (0.97776, 0.98267)
    assert t.base_volume == 32523.238
    assert t.active
    assert t.last_trade_at is not None and int(t.last_trade_at.timestamp() * 1000) == 1796289282015


def test_nonkyc_market_rejects_wrong_symbol_and_bad_fields() -> None:
    with pytest.raises(ParseError, match="symbol"):
        sources.nonkyc_market(fixture("nk_market_EPIC_USDT.json"), "EPIC_XMR")
    good = json.loads(fixture("nk_market_EPIC_USDT.json"))
    for field, value in (("lastPrice", "-1"), ("lastPrice", "NaN"), ("volume", None), ("isActive", "yes"),
                         ("lastTradeAt", "1796289282015")):
        bad = dict(good, **{field: value})
        with pytest.raises(ParseError):
            sources.nonkyc_market(json.dumps(bad).encode(), "EPIC_USDT")
    with pytest.raises(ParseError, match="JSON"):
        sources.nonkyc_market(b"<html>", "EPIC_USDT")


def test_nonkyc_paused_is_inactive() -> None:
    d = dict(json.loads(fixture("nk_market_EPIC_USDT.json")), isPaused=True)
    assert not sources.nonkyc_market(json.dumps(d).encode(), "EPIC_USDT").active


def test_nonkyc_candles() -> None:
    bars = sources.nonkyc_candles(fixture("nk_candles.json"))
    assert bars[0].day == date(2026, 11, 29) and bars[0].close == 1.0889
    assert sources.nonkyc_candles(b'{"meta":{"noData":true}}') == []
    with pytest.raises(ParseError):
        sources.nonkyc_candles(b'{"bars":[{"time":"x"}]}')


def test_majors(cfg: RatesConfig) -> None:
    assert sources.coinbase_ticker(fixture("cb_BTC-USD.json")) == 55805.14
    with pytest.raises(ParseError):
        sources.coinbase_ticker(fixture("cb_XMR-USD.json"))
    kr = sources.kraken_tickers(fixture("kraken.json"), cfg.sources.kraken.pairs)
    assert set(kr) == {"BTC", "ETH", "LTC", "SOL", "XMR", "USDT", "USDC"}
    assert kr["SOL"] == 66.73
    bs = sources.bitstamp_tickers(fixture("bs_all.json"), cfg.sources.bitstamp.pairs)
    assert bs["BTC"] == 55799.57 and "XMR" not in bs
    with pytest.raises(ParseError, match="error"):
        sources.kraken_tickers(b'{"error":["EGeneral:Too many requests"],"result":{}}', cfg.sources.kraken.pairs)


def test_coingecko() -> None:
    assert sources.coingecko_epic(fixture("cg.json")) == 0.964145
    with pytest.raises(ParseError):
        sources.coingecko_epic(b'{"epic-cash":{}}')


def test_frankfurter() -> None:
    q = sources.frankfurter_rates(fixture("ff_latest.json"))
    assert q["AED"].rate == 3.6725 and q["AED"].day == date(2026, 12, 3)
    assert len(q) > 100
    with pytest.raises(ParseError):
        sources.frankfurter_rates(b'[{"date":"2026-12-03","base":"EUR","quote":"USD","rate":1.1}]')
    with pytest.raises(ParseError):
        sources.frankfurter_rates(b"[]")
    series = sources.frankfurter_series(
        b'[{"date":"2026-12-01","base":"USD","quote":"eur","rate":0.9},'
        b'{"date":"2026-12-02","base":"USD","quote":"EUR","rate":0.91}]')
    assert series == {date(2026, 12, 1): {"EUR": 0.9}, date(2026, 12, 2): {"EUR": 0.91}}


def test_ecb_daily_is_per_usd() -> None:
    q = sources.ecb_daily(fixture("ecb.xml"))
    assert q["EUR"].day == date(2026, 12, 2)
    assert q["EUR"].rate == pytest.approx(1 / 1.0856)
    assert q["JPY"].rate == pytest.approx(175.17 / 1.0856)
    assert "USD" not in q
    with pytest.raises(ParseError):
        sources.ecb_daily(b"not xml")


def test_ecb_history() -> None:
    h = sources.ecb_history(fixture("ecb-hist.zip"))
    assert h
    day = max(h)
    assert "EUR" in h[day] and all(v > 0 for v in h[day].values())
    with pytest.raises(ParseError):
        sources.ecb_history(b"PK not a zip")


def test_nbp_tables() -> None:
    a = sources.nbp_table(fixture("nbp_a.json"))
    b = sources.nbp_table(fixture("nbp_b.json"))
    assert a["USD"].rate == 4.0808 and a["USD"].day == date(2026, 12, 2)
    per_usd = sources.nbp_per_usd(a, b)
    assert per_usd["PLN"].rate == 4.0808
    assert per_usd["AUD"].rate == pytest.approx(4.0808 / 2.7064)
    assert set(b) - {"USD"} <= set(per_usd)
    with pytest.raises(ParseError, match="USD"):
        sources.nbp_per_usd(b, None)
