"""The committed currency extract and the back-fill."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import respx

from epic_status.rates import backfill, meta, store
from epic_status.rates.config import RatesConfig
from epic_status.rates.http import Fetcher, build_client

from .conftest import fixture


def test_extract_invariants() -> None:
    cur = meta.load_extract()
    codes = [c["code"] for c in cur]
    assert codes == sorted(codes) and len(codes) == len(set(codes))
    by = {c["code"]: c for c in cur}
    assert {"usd", "eur", "pln", "xau", "btc", "xmr", "usdt"} <= set(by)
    assert by["usd"]["kind"] == "fiat" and by["xau"]["kind"] == "metal" and by["btc"]["kind"] == "crypto"
    assert by["jpy"]["digits"] == 0 and by["usd"]["digits"] == 2
    assert by["eur"]["symbol"] == "€" and by["usd"]["popular"]
    for c in cur:
        assert c["code"] == c["code"].lower() and len(c["code"]) >= 3
        assert c["names"]["en"], c["code"]


async def _no_sleep(_: float) -> None:
    return None


async def test_backfill_epic_and_ecb(tmp_path: Path, cfg: RatesConfig) -> None:
    conn = store.connect(tmp_path / "r.db")
    store.set_point(conn, "epic", 1796428800 + 3600, 5.0)       # a live point for 2026-12-03 wins
    with respx.mock:
        respx.get(cfg.sources.nonkyc.candles_url).mock(httpx.Response(200, content=fixture("nk_candles.json")))
        respx.get(cfg.sources.ecb.hist_url).mock(httpx.Response(200, content=fixture("ecb-hist.zip")))
        async with build_client(cfg.http) as client:
            f = Fetcher(client, cfg.http, sleep=_no_sleep)
            n = await backfill.epic_daily(conn, cfg, f, date(2026, 11, 29), date(2026, 12, 3))
            m = await backfill.fx_ecb(conn, cfg, f, date(2026, 1, 1))
    assert n > 0 and m > 0
    daily = store.series(conn, store.RES_1D, "epic", 0)
    assert 1796428800 - 4 * 86400 in daily                    # 2026-11-29
    assert daily[1796428800] == 5.0
    assert store.fx_history(conn, "EUR")
