"""The mining collector: block readers, the rule that credits a block to a pool, and the
two answers built from it (mining.json, history.json)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from epic_status.db import Database
from epic_status.mining import Mining
from epic_status.models import (
    BlockHeader,
    Chain,
    Difficulty,
    Kind,
    PoolBlock,
    PoolCounts,
    PoolHashrate,
    PoolProbe,
    Source,
    Target,
)
from epic_status.probes.pool import _blocks_epicpool, _blocks_iniaku, _blocks_miningcore

H = "ab" * 32
OTHER = "cd" * 32


def _pool(db: Database, host: str, adapter: str = "iniaku", name: str | None = None) -> int:
    return db.insert_target(
        Target(kind=Kind.POOL, slug=host, endpoint=f"https://{host}", display_host=host, operator=name or host, adapter=adapter, source=Source.SEED)
    )


def _headers(db: Database, rows: list[tuple[int, str, str]], *, ago_s: int = 600) -> None:
    now = datetime.now(UTC)
    db.put_headers(
        Chain.MAINNET,
        [
            BlockHeader(height=h, hash=hs, previous="p", mined_at=now - timedelta(seconds=ago_s - i), proof=proof, total_difficulty=Difficulty())
            for i, (h, hs, proof) in enumerate(rows)
        ],
        keep=5000,
    )


# ---------------------------------------------------------------- block readers


def test_block_readers_read_each_pools_list() -> None:
    ini = _blocks_iniaku({"blocks": [
        {"ts_ms": 1795582480000, "height": 3813236, "algo": "progpow", "maturity": "immature"},
        {"ts_ms": 1795582400000, "height": 3813230, "algo": "randomx", "maturity": "orphaned"},
        {"height": 0, "algo": "progpow"}, "junk",
    ]})
    assert [(b.height, b.algo, b.orphaned, b.hash) for b in ini] == [(3813236, "progpow", False, None), (3813230, "randomx", True, None)]
    assert ini[0].found_at == datetime.fromtimestamp(1795582480, UTC)

    ep = _blocks_epicpool({"items": [{"height": 3813172, "hash": H.upper(), "algo": "randomx", "found_at": "2026-11-25T03:48:06.22441Z", "status": "pending"}]})
    assert ep[0].hash == H and ep[0].algo == "randomx" and not ep[0].orphaned

    mc = _blocks_miningcore("progpow")([{"blockHeight": 3813244, "status": "orphaned", "hash": H, "created": "2026-11-25T05:02:17.771Z"}])
    assert mc[0].algo == "progpow" and mc[0].orphaned


# ---------------------------------------------------------------- crediting


def test_a_block_is_credited_only_when_the_chain_confirms_the_claim(db: Database) -> None:
    m = Mining(db)
    a, b = _pool(db, "a.example"), _pool(db, "b.example")
    _headers(db, [(100, H, "ProgPow"), (101, OTHER, "RandomX"), (102, H, "RandomX"), (103, OTHER, "ProgPow"), (104, H, "Cuckoo")])
    m.record_claims(a, [
        PoolBlock(height=100, algo="progpow"),                 # no hash, algorithm matches: credited
        PoolBlock(height=101, algo="progpow"),                 # wrong algorithm: not credited
        PoolBlock(height=102, algo="randomx", hash=OTHER),     # hash differs: not credited
        PoolBlock(height=103, algo="progpow", orphaned=True),  # the pool's own orphan: not credited
        PoolBlock(height=104, algo="cuckoo"),                  # both claim without a hash: nobody
    ])
    m.record_claims(b, [PoolBlock(height=104, algo="cuckoo"), PoolBlock(height=102, algo="randomx", hash=H)])
    assert m.sync_chain(Chain.MAINNET) == 2
    rows = {r["height"]: r["pool_id"] for r in db.conn.execute("SELECT height, pool_id FROM mined_blocks")}
    assert rows == {100: a, 101: None, 102: b, 103: None, 104: None}


def test_two_claims_one_height_go_to_the_matching_hash(db: Database) -> None:
    m = Mining(db)
    a, b = _pool(db, "a.example"), _pool(db, "b.example")
    _headers(db, [(200, H, "ProgPow")])
    m.record_claims(a, [PoolBlock(height=200, algo="progpow")])
    m.record_claims(b, [PoolBlock(height=200, algo="progpow", hash=H)])
    m.sync_chain(Chain.MAINNET)
    assert db.conn.execute("SELECT pool_id FROM mined_blocks WHERE height = 200").fetchone()[0] == b


def test_a_replaced_block_loses_its_credit(db: Database) -> None:
    m = Mining(db)
    a = _pool(db, "a.example")
    _headers(db, [(300, H, "ProgPow")])
    m.record_claims(a, [PoolBlock(height=300, algo="progpow", hash=H)])
    m.sync_chain(Chain.MAINNET)
    _headers(db, [(300, OTHER, "ProgPow")])   # a reorg put another block at 300
    m.sync_chain(Chain.MAINNET)
    assert db.conn.execute("SELECT pool_id, hash FROM mined_blocks WHERE height = 300").fetchone()[:] == (None, OTHER)


# ---------------------------------------------------------------- answers


def _probe(rx: float, pp: float) -> PoolProbe:
    return PoolProbe(ok=True, miners=10, workers=12, miners_by_algo=PoolCounts(randomx=4, progpow=6), hashrate=PoolHashrate(randomx=rx, progpow=pp, cuckoo=None), fee_percent=2.0, payout=["PPLNS"])


def test_snapshot_shares_states_and_order(db: Database) -> None:
    m = Mining(db)
    big, small, dead, none = _pool(db, "big.example", name="Big"), _pool(db, "small.example"), _pool(db, "dead.example"), _pool(db, "none.example", adapter="none")
    m.record_probe(big, _probe(1.0e7, 2.0e10))
    m.record_probe(small, _probe(1.0e5, 1.0e9))
    m.record_probe(small, PoolProbe(ok=False, error="timeout"))   # failed now, good a moment ago: stale only after 10 min
    _headers(db, [(400 + i, f"{i:064x}", ("ProgPow", "RandomX")[i % 2]) for i in range(10)])
    m.record_claims(big, [PoolBlock(height=400 + i, algo="progpow") for i in (0, 2, 4)])
    m.record_claims(small, [PoolBlock(height=401, algo="randomx")])
    m.sync_chain(Chain.MAINNET)

    snap = m.snapshot(Chain.MAINNET)
    by = {p["slug"]: p for p in snap["pools"]}
    assert [p["slug"] for p in snap["pools"]][:2] == ["big.example", "small.example"]
    assert snap["network"]["blocks_24h"] == {"randomx": 5, "progpow": 5, "cuckoo": 0}
    assert snap["network"]["unattributed_24h"] == {"randomx": 4, "progpow": 2, "cuckoo": 0}
    assert by["big.example"]["algos"]["progpow"]["blocks_24h"] == 3 and by["big.example"]["algos"]["progpow"]["share_24h"] == 0.6
    assert by["big.example"]["algos"]["randomx"]["miners"] == 4 and by["big.example"]["name"] == "Big"
    assert by["small.example"]["state"] == "stale" and by["small.example"]["error"] == "timeout"
    assert by["small.example"]["algos"]["randomx"]["hashrate"] == 1.0e5   # the last good figures
    assert by["dead.example"]["state"] == "down" and by["dead.example"]["algos"] == {}
    assert by["none.example"]["state"] == "unsupported"


def test_history_buckets(db: Database) -> None:
    m = Mining(db)
    a = _pool(db, "a.example")
    m.record_probe(a, _probe(1.0e7, 2.0e10))
    m.record_probe(a, _probe(3.0e7, 4.0e10))
    _headers(db, [(500, H, "ProgPow")], ago_s=30)
    m.record_claims(a, [PoolBlock(height=500, algo="progpow")])
    m.sync_chain(Chain.MAINNET)
    h = m.history(Chain.MAINNET, "24h")
    assert h["step_s"] == 600 and len(h["t"]) == 144
    p = h["pools"][0]
    assert p["hashrate"]["randomx"][-1] == 2.0e7 and p["miners"]["progpow"][-1] == 6
    assert sum(p["blocks"]["progpow"]) == 1 and sum(h["network"]["blocks"]["progpow"]) == 1
    assert p["hashrate"]["cuckoo"][-1] is None


def test_a_claim_without_an_algorithm_needs_the_hash(db: Database) -> None:
    """Some pools do not say which algorithm found a block; then only the hash can tie the
    claim to the chain."""
    m = Mining(db)
    a = _pool(db, "a.example", adapter="veinpool")
    _headers(db, [(600, H, "ProgPow"), (601, OTHER, "RandomX")])
    m.record_claims(a, [PoolBlock(height=600, hash=H), PoolBlock(height=601, hash=H)])
    m.sync_chain(Chain.MAINNET)
    rows = {r["height"]: r["pool_id"] for r in db.conn.execute("SELECT height, pool_id FROM mined_blocks")}
    assert rows == {600: a, 601: None}


# ---------------------------------------------------------------- idle pools


def _snap_pool(slug: str, state: str, blocks: dict[str, int]) -> dict:
    return {
        "slug": slug, "name": slug, "url": f"https://{slug}", "state": state, "error": None,
        "miners": None, "workers": None, "fee_percent": None, "payout": [], "last_block": None, "last_ok_at": None,
        "algos": {k: {"hashrate": 1.0, "miners": 1, "blocks_24h": b, "share_24h": b / 10, "last_block": None} for k, b in blocks.items()},
    }


def test_idle_pools_go_last_and_leave_the_algorithm_cards() -> None:
    """No block in 24 hours that the chain confirms, or down, or no API: the same rule as
    the explorer's Mining page. Stale pools that found blocks stay."""
    from epic_status.render import idle_slugs, mining_view

    snap = {
        "network": {"blocks_24h": {"randomx": 10, "progpow": 10, "cuckoo": 0}, "unattributed_24h": {"randomx": 7, "progpow": 9, "cuckoo": 0}},
        "pools": [
            _snap_pool("quiet.example", "ok", {"randomx": 0, "progpow": 0}),
            _snap_pool("busy.example", "stale", {"randomx": 3, "progpow": 1}),
            _snap_pool("dead.example", "down", {}),
        ],
    }
    assert idle_slugs(snap) == {"quiet.example", "dead.example"}
    v = mining_view(snap, None)
    assert [r["slug"] for r in v["active_rows"]] == ["busy.example"]
    assert [r["slug"] for r in v["idle_rows"]] == ["quiet.example", "dead.example"]
    assert all(l["slug"] == "busy.example" for a in v["algos"] for l in a["legend"])


def test_when_every_pool_is_idle_none_is_folded() -> None:
    from epic_status.render import idle_slugs

    snap = {"pools": [_snap_pool("a.example", "ok", {"progpow": 0}), _snap_pool("b.example", "down", {})]}
    assert idle_slugs(snap) == set()


# ---------------------------------------------------------------- cuckoo units


def test_cuckoo_difficulty_rates_are_read_as_graphs() -> None:
    """IniAku and Epic Pool give Cuckoo as difficulty a second; the API means graphs."""
    from epic_status.probes.pool import CUCKOO_DIFF_PER_GRAPH, _hist_epicpool, _hist_iniaku

    assert round(CUCKOO_DIFF_PER_GRAPH, 3) == 188.952
    (row,) = _hist_iniaku({"buckets": [{"algo": "cuckoo", "ts_ms": 1795582480000, "hashrate_hps": 188952.38}]})
    assert round(row[2]) == 1000
    (row,) = _hist_epicpool("cuckoo")({"points": [{"t": "2026-12-02T10:00:00Z", "hashrate": 18895.238}]})
    assert round(row[2]) == 100
    (row,) = _hist_epicpool("progpow")({"points": [{"t": "2026-12-02T10:00:00Z", "hashrate": 5.0e9}]})
    assert row[2] == 5.0e9


def test_stored_cuckoo_figures_are_converted_once(db: Database) -> None:
    from epic_status.probes.pool import CUCKOO_DIFF_PER_GRAPH

    ini, rp = _pool(db, "ini.example", adapter="iniaku"), _pool(db, "rp.example", adapter="rplant")
    m = Mining(db)
    for t in (ini, rp):
        m.record_probe(t, PoolProbe(ok=True, hashrate=PoolHashrate(randomx=None, progpow=None, cuckoo=188952.38)))
    db.conn.execute("DELETE FROM data_fixes")
    Mining(db)
    Mining(db)   # the second construction changes nothing
    rates = dict(db.conn.execute("SELECT target_id, hashrate_sum FROM pool_series WHERE algo = 'cuckoo'").fetchall())
    assert round(rates[ini]) == 1000 and rates[rp] == 188952.38
    by = {p["slug"]: p for p in m.snapshot(Chain.MAINNET)["pools"]}
    assert round(by["ini.example"]["algos"]["cuckoo"]["hashrate"]) == 1000      # last good figures too
    assert by["rp.example"]["algos"]["cuckoo"]["hashrate"] == 188952.38
    assert round(188952.38 / CUCKOO_DIFF_PER_GRAPH) == 1000


# ---------------------------------------------------------------- network hashrate


def test_network_rates_are_work_over_solve_time(db: Database) -> None:
    """Every header adds each algorithm's current target to `total_difficulty`; a block's
    work is that step for its own algorithm, and its solve time the gap to the block
    before it, whatever that one's algorithm."""
    from epic_status.probes.pool import CUCKOO_DIFF_PER_GRAPH

    start = datetime.now(UTC) - timedelta(hours=2)
    tot = {"randomx": 0, "progpow": 0, "cuckatoo": 0}
    step = {"randomx": 3_000_000_000, "progpow": 2_000_000_000_000, "cuckatoo": 1_000_000_000}
    proofs = ("RandomX", "ProgPow", "RandomX", "ProgPow", "Cuckoo")
    gaps = {"RandomX": 60, "ProgPow": 50, "Cuckoo": 40}
    t, rows = start, []
    for i in range(100):
        proof = proofs[i % 5]
        t += timedelta(seconds=gaps[proof])
        for k in tot:
            tot[k] += step[k]
        rows.append(BlockHeader(height=1000 + i, hash=f"{i:064x}", previous="p", mined_at=t, proof=proof, total_difficulty=Difficulty(**tot)))
    db.put_headers(Chain.MAINNET, rows, keep=5000)
    rates = Mining(db).network_rates(Chain.MAINNET, int(start.timestamp()))
    assert rates["randomx"] == 3_000_000_000 / 60
    assert rates["progpow"] == 2_000_000_000_000 / 50
    assert rates["cuckoo"] == 1_000_000_000 / 40 / CUCKOO_DIFF_PER_GRAPH
    # Too few blocks of an algorithm in the window: no estimate rather than a wild one.
    assert Mining(db).network_rates(Chain.MAINNET, int((t - timedelta(minutes=5)).timestamp())) == {"randomx": None, "progpow": None, "cuckoo": None}
