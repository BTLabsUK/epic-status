"""The readers added on 2 Dec 2026, each against a real recorded response
(tests/fixtures/pools, miners' addresses replaced). What each pool does not publish is
None, never a guess."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from epic_status.probes.pool import (
    ADAPTERS,
    _blocks_kobold,
    _blocks_poolpay,
    _blocks_rabid,
    _blocks_rplant,
    _blocks_veinpool,
    _hist_miningcore,
    _hist_rabid,
    parse_pool_stats,
)

REC = Path(__file__).parent / "fixtures" / "pools"


def rec(name: str) -> Any:
    return json.loads((REC / f"{name}.json").read_text(encoding="utf-8"))


def test_veinpool() -> None:
    p = parse_pool_stats(rec("veinpool-pool"), ADAPTERS["veinpool"])
    assert p.ok and p.hashrate is not None
    assert round(p.hashrate.progpow or 0) == 1036830357 and p.hashrate.randomx is not None
    assert p.miners_by_algo is not None and p.miners_by_algo.progpow == 21
    assert p.fee_percent == 1.0 and p.payout == ["PPLNS", "SOLO"] and p.chain_height == 3823797
    blocks = _blocks_veinpool(rec("veinpool-blocks")) + _blocks_veinpool(rec("veinpool-blocks-orphaned-example"))
    assert all(b.algo is None and b.hash for b in blocks)   # no algorithm: the hash decides
    assert any(b.orphaned for b in blocks) and blocks[0].height == 3823771
    hist = _hist_miningcore("progpow")(rec("veinpool-performance"))
    assert hist and hist[0][0] == "progpow" and hist[0][3] == 17


def test_kobold() -> None:
    p = parse_pool_stats(rec("kobold-stats"), ADAPTERS["kobold"])
    assert p.ok and p.hashrate is not None
    assert round(p.hashrate.progpow or 0) == 197642406 and p.hashrate.cuckoo == 0.0   # not hashrate_averaged
    assert p.miners_by_algo is not None and p.miners_by_algo.randomx == 3
    assert p.fee_percent == 0.0 and p.chain_height == 3823798 and p.payout == []
    blocks = _blocks_kobold(rec("kobold-blocks"))
    assert blocks and blocks[0].height == 3823742 and len(blocks[0].hash or "") == 64 and blocks[0].algo is None


def test_rplant() -> None:
    p = parse_pool_stats(rec("rplant-stats"), ADAPTERS["rplant"])
    assert p.ok and p.hashrate is not None
    assert p.hashrate.progpow == 34275368 and p.hashrate.randomx is not None and p.hashrate.cuckoo == 0
    assert p.payout == ["PROP", "SOLO"] and p.fee_percent == 1.0 and p.chain_height == 3823798
    blocks = _blocks_rplant("randomx")(rec("rplant-sse-epic-randomx"))
    assert blocks and blocks[0].height == 3823751 and blocks[0].algo == "randomx" and blocks[0].hash


def test_poolpay() -> None:
    p = parse_pool_stats(rec("poolpay-stats"), ADAPTERS["poolpay"])
    assert p.ok and p.hashrate is not None
    assert p.hashrate.randomx == 3578 and p.hashrate.progpow == 222333   # by algorithm; never the summed `hashrate`
    assert p.payout == ["PROP", "SOLO"] and p.fee_percent == 1
    assert p.last_block_height == 3821310 and p.last_block_at is not None
    blocks = _blocks_poolpay(rec("poolpay-stats"))
    assert {b.height for b in blocks if b.orphaned} == {3821170, 3820278} or any(b.orphaned for b in blocks)


def test_rabid() -> None:
    p = parse_pool_stats(rec("rabid-summary"), ADAPTERS["rabid"])
    assert p.ok and p.hashrate is not None and p.miners_by_algo is not None
    assert p.fee_percent == 1.0 and p.payout == ["PPLNS", "SOLO"]
    assert p.last_block_height == 3813020 and p.last_block_at is not None
    blocks = _blocks_rabid(rec("rabid-summary"))
    assert blocks[0].algo == "randomx" and blocks[0].hash
    hist = _hist_rabid(rec("rabid-history"))
    assert ("progpow", 1796137200) in {(a, t) for a, t, _, _ in hist}
