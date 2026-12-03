"""Whole collector runs against recorded answers (respx): files, serials, schedule,
backoff on 429, the lock, and `rates verify`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
import respx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from typer.testing import CliRunner

from epic_status.signed_public import load_keyring
from epic_status.rates import collect, meta, sign, store
from epic_status.rates.cli import app as rates_app
from epic_status.rates.config import RatesConfig
from epic_status.rates.http import Fetcher, build_client

from .conftest import NOW, fixture

NK = "https://api.nonkyc.io/api/v2/market/getbysymbol/"
CB = "https://api.exchange.coinbase.com/products/"


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
def mock() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        for sym in ("EPIC_USDT", "EPIC_XMR", "XMR_USDT"):
            router.get(NK + sym, name=f"nk_{sym}").mock(httpx.Response(200, content=fixture(f"nk_market_{sym}.json")))
        for prod in ("BTC-USD", "ETH-USD", "LTC-USD", "SOL-USD", "USDT-USD"):
            router.get(f"{CB}{prod}/ticker", name=f"cb_{prod}").mock(
                httpx.Response(200, content=fixture(f"cb_{prod}.json")))
        router.get("https://api.kraken.com/0/public/Ticker", name="kraken").mock(
            httpx.Response(200, content=fixture("kraken.json")))
        router.get("https://www.bitstamp.net/api/v2/ticker/", name="bitstamp").mock(
            httpx.Response(200, content=fixture("bs_all.json")))
        router.get("https://api.frankfurter.dev/v2/rates", name="frankfurter").mock(
            httpx.Response(200, content=fixture("ff_latest.json")))
        router.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", name="ecb").mock(
            httpx.Response(200, content=fixture("ecb.xml")))
        router.get("https://api.nbp.pl/api/exchangerates/tables/A/", name="nbp_a").mock(
            httpx.Response(200, content=fixture("nbp_a.json")))
        router.get("https://api.nbp.pl/api/exchangerates/tables/B/", name="nbp_b").mock(
            httpx.Response(200, content=fixture("nbp_b.json")))
        router.get("https://api.coingecko.com/api/v3/simple/price", name="coingecko").mock(
            httpx.Response(200, content=fixture("cg.json")))
        yield router


@pytest.fixture
def paths(tmp_path: Path) -> collect.Paths:
    return collect.Paths(db=tmp_path / "state" / "rates.db", out=tmp_path / "out",
                         price=tmp_path / "price" / "price.json")


@pytest.fixture
def ring(tmp_path: Path, key: Ed25519PrivateKey) -> Path:
    import base64
    raw = sign.public_raw(key)
    path = tmp_path / "ring.json"
    path.write_text(json.dumps({"keys": [{"keyid": sign.keyid_of(raw), "rank": 1, "label": "test",
                                          "public_key": base64.b64encode(raw).decode()}]}))
    return path


class Runner:
    def __init__(self, cfg: RatesConfig, paths: collect.Paths, key: Ed25519PrivateKey):
        self.cfg, self.paths, self.key = cfg, paths, key
        self.meta = meta.load_extract()

    async def __call__(self, offset_s: float = 0) -> collect.RunResult:
        async with build_client(self.cfg.http) as client:
            conn = store.connect(self.paths.db)
            try:
                return await collect.run(conn, self.cfg, Fetcher(client, self.cfg.http, sleep=_no_sleep),
                                         self.paths, self.key, self.meta, now=NOW + timedelta(seconds=offset_s))
            finally:
                conn.close()

    def db(self) -> sqlite3.Connection:
        return store.connect(self.paths.db)


@pytest.fixture
def runner(cfg: RatesConfig, paths: collect.Paths, key: Ed25519PrivateKey) -> Runner:
    return Runner(cfg, paths, key)


def verified(path: Path, ptype: str, ring: Path) -> dict[str, Any]:
    payload, _ = sign.verify_bytes(path.read_bytes(), ptype, load_keyring(ring), NOW)
    return payload


async def test_full_run(runner: Runner, paths: collect.Paths, ring: Path, mock: respx.MockRouter) -> None:
    r = await runner()
    assert r.published.status == "ok" and r.published.markets == 2
    assert r.published.usd is not None and 0.96 < r.published.usd < 0.99
    assert r.coingecko == 0.964145
    assert str(r.fx_date) == "2026-12-03" or str(r.fx_date) == "2026-12-02"
    assert mock["nbp_a"].calls.last.request.url.params["format"] == "json"
    assert mock["kraken"].calls.last.request.headers["user-agent"] == "epic-status-rates/1"

    latest = verified(paths.out / "latest.json", sign.RATES_TYPE, ring)
    assert latest["serial"] == int(NOW.timestamp())
    assert latest["epic"]["status"] == "ok" and latest["epic"]["markets"] == 2
    assert latest["epic"]["change_24h"] is None
    rates = latest["rates"]
    assert rates["usd"] == latest["epic"]["usd"]
    assert all(k == k.lower() for k in rates)
    assert {"eur", "gbp", "pln", "jpy", "btc", "xmr", "usdt", "xau", "bmd", "fkp"} <= set(rates)
    assert "kpw" not in rates and "ved" not in rates
    assert rates["bmd"] == rates["usd"]
    assert rates["xmr"] == pytest.approx(rates["usd"] / 348.21, rel=0.02)
    fiat = [c for c in rates if c not in {"btc", "eth", "ltc", "sol", "xmr", "usdt", "usdc"}]
    assert len(fiat) > 150

    cur = verified(paths.out / "currencies.json", sign.CURRENCIES_TYPE, ring)
    assert {c["code"] for c in cur["currencies"]} == set(rates)
    assert cur["expires_at"] == "2027-12-03T09:20:00Z"

    hist = sorted(p.stem for p in (paths.out / "history").glob("*.json"))
    assert hist == sorted(rates)
    eur = verified(paths.out / "history" / "eur.json", sign.HISTORY_TYPE, ring)
    assert eur["code"] == "eur" and eur["series"]["1d"]["v"][-1] == rates["eur"]
    assert eur["expires_at"] == "2026-12-10T09:20:00Z"
    assert sorted(p.stem for p in (paths.out / "daily").glob("*.json")) == hist
    day = verified(paths.out / "daily" / "eur.json", sign.HISTORY_TYPE, ring)
    assert set(day["series"]) == {"all"} and day["series"]["all"]["step"] == 86400
    assert day["series"]["all"]["v"][-1] == rates["eur"]

    price = json.loads(paths.price.read_bytes()) if paths.price else {}
    assert set(price) == {"schema", "coin", "source", "updated_at", "source_updated_at", "prices"}
    assert price["source"] == "epic-status" and len(price["prices"]) == 14

    health = json.loads((paths.out / "health.json").read_bytes())
    assert health["epic"]["coingecko"]["usd"] == 0.964145
    assert {s["id"] for s in health["sources"] if s["ok"]} >= {"nonkyc", "coinbase", "kraken", "bitstamp",
                                                               "frankfurter", "ecb", "nbp", "coingecko"}
    assert health["fx"]["currencies"] == len(fiat)
    assert health["files"]["latest_serial"] == latest["serial"]
    assert {m["id"]: m["used"] for m in health["epic"]["markets_detail"]} == {
        "nonkyc:EPIC_USDT": True, "nonkyc:EPIC_XMR": True}
    for p in paths.out.rglob("*"):
        assert not p.name.startswith("."), p      # no temp files left


async def test_second_run_schedule_and_serials(runner: Runner, paths: collect.Paths, ring: Path,
                                               mock: respx.MockRouter) -> None:
    await runner()
    first = verified(paths.out / "latest.json", sign.RATES_TYPE, ring)["serial"]
    hist_mtime = (paths.out / "history" / "eur.json").stat().st_mtime_ns
    r = await runner(60)
    second = verified(paths.out / "latest.json", sign.RATES_TYPE, ring)["serial"]
    assert second == first + 60
    for name in ("frankfurter", "ecb", "nbp_a", "nbp_b", "coingecko"):
        assert mock[name].call_count == 1, name           # not due again yet
    assert mock["nk_EPIC_USDT"].call_count == 2 and mock["kraken"].call_count == 2
    assert "history/*" not in r.files and "currencies.json" not in r.files and "daily/*" not in r.files
    assert (paths.out / "history" / "eur.json").stat().st_mtime_ns == hist_mtime
    # Frankfurter's cached answer still feeds the merge.
    assert r.rates["eur"] == pytest.approx(verified(paths.out / "latest.json", sign.RATES_TYPE, ring)["rates"]["eur"])
    r = await runner(15 * 60)
    assert mock["frankfurter"].call_count == 2 and mock["coingecko"].call_count == 2
    assert "history/*" in r.files


async def test_serial_monotonic_even_if_the_clock_steps_back(runner: Runner, paths: collect.Paths,
                                                             ring: Path, mock: respx.MockRouter) -> None:
    await runner(120)
    a = json.loads(paths.out.joinpath("health.json").read_bytes())["files"]["latest_serial"]
    await runner(0)
    b = json.loads(paths.out.joinpath("health.json").read_bytes())["files"]["latest_serial"]
    assert b == a + 1


async def test_429_backs_off(runner: Runner, mock: respx.MockRouter, cfg: RatesConfig) -> None:
    mock["kraken"].mock(httpx.Response(429, headers={"Retry-After": "120"}))
    r = await runner()
    kraken = next(s for s in r.health["sources"] if s["id"] == "kraken")
    assert not kraken["ok"] and kraken["last_error"] == "HTTP 429"
    assert kraken["backoff_until"] == sign.fmt_ts(NOW + timedelta(seconds=cfg.http.backoff_429_s))
    assert mock["kraken"].call_count == 1               # a 429 is not retried within the run
    await runner(60)
    assert mock["kraken"].call_count == 1               # on hold
    mock["kraken"].mock(httpx.Response(200, content=fixture("kraken.json")))
    r = await runner(cfg.http.backoff_429_s + 1)
    assert mock["kraken"].call_count == 2
    assert next(s for s in r.health["sources"] if s["id"] == "kraken")["ok"]


async def test_repeated_429_doubles_the_hold(runner: Runner, mock: respx.MockRouter, cfg: RatesConfig) -> None:
    mock["coingecko"].mock(httpx.Response(429))
    await runner()
    r = await runner(601)                               # CoinGecko is due every 10 min
    assert mock["coingecko"].call_count == 2
    cg = next(s for s in r.health["sources"] if s["id"] == "coingecko")
    assert cg["backoff_until"] == sign.fmt_ts(NOW + timedelta(seconds=601 + 2 * cfg.http.backoff_429_s))


async def test_exchange_down_keeps_the_price_then_stale(runner: Runner, paths: collect.Paths, ring: Path,
                                                        mock: respx.MockRouter) -> None:
    first = await runner()
    for sym in ("EPIC_USDT", "EPIC_XMR", "XMR_USDT"):
        mock[f"nk_{sym}"].mock(httpx.Response(503))
    r = await runner(600)                         # a 10-minute break is not an outage yet
    assert r.published.usd == first.published.usd and r.published.status == "ok"
    assert verified(paths.out / "latest.json", sign.RATES_TYPE, ring)["epic"]["status"] == "ok"
    nk = next(s for s in r.health["sources"] if s["id"] == "nonkyc")
    assert not nk["ok"] and nk["failing_s"] == 0
    assert {m["id"]: m["out_s"] for m in r.health["epic"]["markets_detail"]} == {
        "nonkyc:EPIC_USDT": 0, "nonkyc:EPIC_XMR": 0}
    r = await runner(1900)
    assert r.published.status == "stale"
    nk = next(s for s in r.health["sources"] if s["id"] == "nonkyc")
    assert not nk["ok"] and nk["last_error"] == "HTTP 503"


async def test_fx_down_serves_cached_tables(runner: Runner, mock: respx.MockRouter) -> None:
    await runner()
    for name in ("frankfurter", "ecb", "nbp_a", "nbp_b"):
        mock[name].mock(httpx.Response(500))
    r = await runner(16 * 60)
    assert len(r.rates) > 150
    ff = next(s for s in r.health["sources"] if s["id"] == "frankfurter")
    assert not ff["ok"]


async def test_bad_answer_is_a_parse_error(runner: Runner, mock: respx.MockRouter) -> None:
    mock["bitstamp"].mock(httpx.Response(200, content=b"<html>maintenance</html>"))
    r = await runner()
    bs = next(s for s in r.health["sources"] if s["id"] == "bitstamp")
    assert bs["last_error"].startswith("parse:")


def test_lock(tmp_path: Path) -> None:
    db = tmp_path / "rates.db"
    with collect.run_lock(db):
        with pytest.raises(collect.Busy):
            with collect.run_lock(db):
                pass
    with collect.run_lock(db):
        pass


@pytest.mark.parametrize(("now", "weekday", "want"), [
    ("2026-12-03T09:20", None, "2026-12-02"),    # Thu before 15:00: Wednesday's table
    ("2026-12-03T15:30", None, "2026-12-03"),
    ("2026-12-06T12:00", None, "2026-12-04"),    # Sunday: Friday's
    ("2026-12-07T09:00", None, "2026-12-04"),    # Monday morning: still Friday's
    ("2026-12-03T12:00", 2, "2026-12-02"),       # weekly table B: Wednesdays
    ("2026-12-02T09:00", 2, "2026-11-25"),
])
def test_expected_day(now: str, weekday: int | None, want: str) -> None:
    from datetime import UTC, datetime
    got = collect.expected_day(datetime.fromisoformat(now).replace(tzinfo=UTC), "15:00" if weekday is None
                               else "11:30", weekday)
    assert got.isoformat() == want


async def test_verify_command(runner: Runner, paths: collect.Paths, ring: Path, mock: respx.MockRouter,
                              monkeypatch: pytest.MonkeyPatch) -> None:
    await runner()
    # `verify` checks expiry against the real clock; the files were issued at NOW.
    import epic_status.rates.cli as cli_mod

    class Frozen(cli_mod.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return NOW

    monkeypatch.setattr(cli_mod, "datetime", Frozen)
    res = CliRunner().invoke(rates_app, ["verify", str(paths.out), "--keyring", str(ring)])
    assert res.exit_code == 0, res.output
    assert "files verified" in res.output and "ok latest.json" in res.output
    (paths.out / "history" / "eur.json").write_bytes(b"{}")
    res = CliRunner().invoke(rates_app, ["verify", str(paths.out), "--keyring", str(ring)])
    assert res.exit_code == 1 and "REJECTED history/eur.json: malformed" in res.output
