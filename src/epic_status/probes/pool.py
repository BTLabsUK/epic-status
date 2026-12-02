"""Mining pool probes: one parser, one output, a reader per pool API.

Pools are the one monitored kind with no protocol. A node speaks Epic's JSON-RPC
and a relay speaks the Epicbox WebSocket handshake, so one probe covers every host
of that kind forever. A pool exposes whatever its author wrote: different path,
different envelope, different names and units for the same number.

So the work is split in two, and only one half knows about any particular pool:

* `parse_pool_stats` is the parser. It takes a decoded response and the adapter named
  in the registry, and returns a `PoolProbe` — the same fields, in the same units, for
  every pool. The request, the status codes, the rules about what a believable value
  is and everything after the parser (scoring, the board, the API) are shared.
* A **reader** is the half that knows one API. It is a function from that API's JSON
  to a `PoolProbe`, registered in `ADAPTERS` under the name the registry uses.

Adding a pool
-------------
1. Record a real response and put it in tests/test_pool_probe.py.
2. Write `_read_<name>(payload) -> PoolProbe`. Use the helpers below for every value
   (`_count`, `_rate`, `_when`, `_payout`), raise `Unreadable` when the response is not
   the stats document, and leave a field None when the API does not publish it.
3. Add `"<name>": PoolAdapter(path=..., read=_read_<name>)` to `ADAPTERS`. An API whose
   main document lacks a field another route has may add `extra_paths` and an `enrich`
   function (see `minefleet`); a failed extra fetch never makes a good probe bad.
4. Add the `[[pool]]` entry to config/targets.toml with `adapter = "<name>"`.

Nothing else changes: the row, the panel and status.json are fed from `PoolProbe`.

The output, and what each field means
-------------------------------------
`miners` and `workers` are connected accounts and rigs. `hashrate` is one figure per
algorithm, on that algorithm's own turns, in H/s (Cuckoo: graphs/s); there is no total,
because the three are not the same unit. `fee_percent` is a percentage. `payout` is the
payout schemes the pool names. `last_block_height` and `last_block_at` are the last
block the pool FOUND. `chain_height` is the tip of the pool's own node.

Those last two are different numbers and one of the APIs names the first like the
second. iniaku's `poolStats.currentHeight` is identical to `poolBlocks.lastFound` and to
`latest[0].blockHeight`, every time it has been sampled: it is the height of the last
block the pool found. Measured against a live tip of 3721265, a nine-miner pool reported
3721246 while entirely healthy, having simply not won a block for eighteen minutes.

So the last block found must never be compared to the chain tip: the expected gap
scales inversely with the pool's share, and doing so puts a red light on a pool for
the crime of being small. What is honest is its AGE, reported as a fact and not as a
verdict. `chain_height` is filled only by a reader whose API documents the field as the
chain height (epicpool's `height`), and is left None otherwise.

A status code proves nothing about a stats route: one pool's API host used to answer
200 with an endpoint index for any path. Every reader therefore requires the fields
that make the response a stats document before the probe is called good.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from ..models import PoolBlock, PoolCounts, PoolHashrate, PoolProbe, Reason
from ..net import Resolved, classify_http_error, pinned_url


class Unreadable(Exception):
    """The response is not the stats document this reader knows. The message is shown
    on the row, so it says what was missing."""


@dataclass(frozen=True)
class BlockRoute:
    """One route that lists blocks the pool says it found, and the function that reads
    it into `PoolBlock`s. Read on the mining collector's slower cadence, not per probe."""

    path: str
    read: Callable[[Any], list[PoolBlock]]
    # A server-sent event stream: only the first `data:` event is read, then the
    # connection is closed (rplant sends its block list that way).
    stream: bool = False


@dataclass(frozen=True)
class HistoryRoute:
    """A route with the pool's own recent past, as (algorithm, unix time, hashrate,
    miners or None) points. Read on the slow cadence; used only where the collector has
    no reading of its own, so the charts begin with the day the pool remembers."""

    path: str
    read: Callable[[Any], list[tuple[str, int, float, int | None]]]


@dataclass(frozen=True)
class PoolAdapter:
    """One pool API: where its stats are, and the function that reads them."""

    path: str
    read: Callable[[dict[str, Any]], PoolProbe]
    # The pool's own list of the blocks it found, if it publishes one; several routes
    # where the API splits it (one per algorithm). Empty: no block list.
    blocks: tuple[BlockRoute, ...] = ()
    history: tuple[HistoryRoute, ...] = ()
    # Optional second requests, made only after the main probe is good. `enrich` gets
    # the probe and one decoded body per path, None where that fetch or decode failed,
    # and returns the probe with whatever it could add.
    extra_paths: tuple[str, ...] = ()
    enrich: Callable[[PoolProbe, list[Any]], PoolProbe] | None = None


# ---------------------------------------------------------------------- helpers
#
# Every value a reader takes from a response goes through one of these, so a quoted
# number, a negative count or a NaN is handled once, the same way, for every pool.


def _as_int(value: Any) -> int | None:
    # Accepts the string forms too: these APIs are not consistent about quoting
    # numbers, and a quoted integer is not a reason to call a pool broken.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
        return int(number) if math.isfinite(number) else None
    return None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _count(value: Any) -> int | None:
    """Miners, workers, a block height: a whole number that cannot be negative."""
    number = _as_int(value)
    return number if number is not None and number >= 0 else None


def _rate(value: Any) -> float | None:
    """A hashrate. Zero is a value: an algorithm nobody mines on this pool."""
    number = _as_float(value)
    if number is None or not math.isfinite(number) or number < 0:
        return None
    return number


#: Cuckoo difficulty per graph: the Cuckatoo31 graph weight, 7936, over the 42-cycle.
#: IniAku and Epic Pool report Cuckoo as difficulty a second, the unit the official
#: explorer prints as "Gps" (Epic Pool's network figure is the difficulty over 60 s,
#: about 19 million); rplant, and this service, mean graphs a second, about fifty
#: thousand for the whole network. Read as graphs, IniAku's figure was four networks.
CUCKOO_DIFF_PER_GRAPH = 7936 / 42


def _graphs(value: Any) -> float | None:
    """A Cuckoo rate given as difficulty a second, in graphs a second."""
    rate = _rate(value)
    return rate / CUCKOO_DIFF_PER_GRAPH if rate is not None else None


def _fee(value: Any) -> float | None:
    """A fee already in percent. Outside 0-100 it is not a fee, whatever the unit was,
    and nothing is published rather than a number that is wrong by a factor of a hundred
    — the `200.00%` an API produced the day it changed `"0.02"` to `"2"`."""
    number = _as_float(value)
    if number is None or not math.isfinite(number) or not 0 <= number <= 100:
        return None
    return number


def _when(value: Any) -> datetime | None:
    """A block time: Unix seconds, or an ISO 8601 string. Always timezone-aware, since a
    naive datetime silently compares wrong against `datetime.now(UTC)`."""
    stamp = _as_int(value)
    if stamp is None and isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    if stamp is None or stamp <= 0:
        return None
    try:
        return datetime.fromtimestamp(stamp, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _payout(value: Any) -> list[str]:
    """Payout schemes as the pool names them, upper-cased, in the pool's order."""
    names = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    seen: list[str] = []
    for name in names:
        if isinstance(name, str) and name.strip() and len(name) <= 16:
            label = name.strip().upper()
            if label not in seen:
                seen.append(label)
    return seen


def _section(root: dict[str, Any], key: str) -> dict[str, Any]:
    value = root.get(key)
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------- readers


def _read_iniaku(payload: dict[str, Any]) -> PoolProbe:
    """epic.iniaku.my.id, `GET /api/pool/stats`.

    `{"status": true, "data": {"poolInfo", "poolStats", "poolBlocks"}}`. The envelope is
    checked rather than tolerated: silently accepting the bare object too would hide the
    day the pool changes it.
    """
    if payload.get("status") is not True:
        raise Unreadable("API reported status false")
    root = payload.get("data")
    if not isinstance(root, dict):
        raise Unreadable("no stats object in response")
    stats = root.get("poolStats")
    if not isinstance(stats, dict):
        raise Unreadable("no poolStats in response (wrong path?)")

    # `currentHeight` is the last block FOUND under a misleading name (see the module
    # note), so it is never published as a chain height. Requiring it is what tells a
    # stats document from any other JSON object the host might answer with.
    found_height = _count(stats.get("currentHeight"))
    if found_height is None:
        raise Unreadable("poolStats carried no currentHeight")

    info = _section(root, "poolInfo")
    blocks = _section(root, "poolBlocks")

    last_at: datetime | None = None
    latest = blocks.get("latest")
    if isinstance(latest, list) and latest and isinstance(latest[0], dict):
        last_at = _when(latest[0].get("time"))

    return PoolProbe(
        ok=True,
        miners=_count(stats.get("activeUsers")),
        workers=_count(stats.get("activeWorkers")),
        miners_by_algo=PoolCounts(
            randomx=_count(stats.get("onlineRandomX")),
            progpow=_count(stats.get("onlineProgPow")),
            cuckoo=_count(stats.get("onlineCuckoo")),
        ),
        # The one-hour figures. The API also carries `hashrate10m*`, which reads zero for
        # an algorithm whose turn has not come up in ten minutes.
        hashrate=PoolHashrate(
            randomx=_rate(stats.get("hashrateRandomX")),
            progpow=_rate(stats.get("hashrateProgPow")),
            cuckoo=_graphs(stats.get("hashrateCuckoo")),
        ),
        # Percent, as the string "2". It was the fraction "0.02" until November 2026.
        fee_percent=_fee(info.get("fee")),
        payout=_payout(info.get("method")),
        # `lastFound` and `currentHeight` are the same number; prefer the honestly named
        # one and fall back to the other.
        last_block_height=_count(blocks.get("lastFound")) or found_height,
        last_block_at=last_at,
    )


def _read_epicpool(payload: dict[str, Any]) -> PoolProbe:
    """epicpool.io, `GET /api/v1/pool/summary` — its "flat and stable" document for
    aggregators, described in https://epicpool.io/api/v1/openapi.json.

    Everything is per algorithm under `algos`. `hashrate` there is the on-turn figure
    (the one a miner sees); `hashrate_average` includes the other algorithms' turns and
    is not used. `height` is documented as the chain height, so it is the one
    `chain_height` this module publishes.
    """
    algos = payload.get("algos")
    if not isinstance(algos, dict) or not algos:
        raise Unreadable("no algos in response (wrong path?)")
    chain_height = _count(payload.get("height"))
    if chain_height is None:
        raise Unreadable("summary carried no height")

    per_algo = {
        str(name).lower(): entry for name, entry in algos.items() if isinstance(entry, dict)
    }

    def total(key: str) -> int | None:
        values = [_count(entry.get(key)) for entry in per_algo.values()]
        known = [v for v in values if v is not None]
        # An account mining two algorithms is counted under both; the summary has no
        # pool-wide figure, and for workers the sum is exact.
        return sum(known) if known else None

    last_height: int | None = None
    last_at: datetime | None = None
    for entry in per_algo.values():
        block = entry.get("last_block")
        if not isinstance(block, dict):
            continue
        height = _count(block.get("height"))
        if height is not None and (last_height is None or height > last_height):
            last_height, last_at = height, _when(block.get("time"))

    def rate(name: str) -> float | None:
        if name not in per_algo:
            return None
        return (_graphs if name == "cuckoo" else _rate)(per_algo[name].get("hashrate"))

    def miners(name: str) -> int | None:
        return _count(per_algo[name].get("miners")) if name in per_algo else None

    return PoolProbe(
        ok=True,
        miners=total("miners"),
        workers=total("workers"),
        miners_by_algo=PoolCounts(
            randomx=miners("randomx"), progpow=miners("progpow"), cuckoo=miners("cuckoo")
        ),
        hashrate=PoolHashrate(
            randomx=rate("randomx"), progpow=rate("progpow"), cuckoo=rate("cuckoo")
        ),
        fee_percent=_fee(payload.get("fee_percent")),
        payout=_payout(payload.get("payout_scheme")),
        last_block_height=last_height,
        last_block_at=last_at,
        chain_height=chain_height,
    )


def _read_minefleet(payload: dict[str, Any]) -> PoolProbe:
    """pool.minefleet.fr, `GET /api/pools` (Miningcore-style, cached 30 s).

    `{"pools": [...]}` holds every coin the pool mines. Epic Cash is two entries, one
    per algorithm, told apart by `coin.algorithm` (ProgPoW, RandomX); there is no Cuckoo.
    `networkStats.blockHeight` is the node's chain height. The list carries no height of
    the last block found: `_enrich_minefleet` adds it from the blocks routes.
    """
    pools = payload.get("pools")
    if not isinstance(pools, list):
        raise Unreadable("no pools in response (wrong path?)")
    entries = [
        p
        for p in pools
        if isinstance(p, dict) and _section(p, "coin").get("symbol") == "EPIC"
    ]
    if not entries:
        raise Unreadable("no EPIC pool in response")

    def total(section: str, key: str) -> int | None:
        known = [v for p in entries if (v := _count(_section(p, section).get(key))) is not None]
        return sum(known) if known else None

    rates: dict[str, float | None] = {}
    connected: dict[str, int | None] = {}
    for p in entries:
        algo = _section(p, "coin").get("algorithm")
        if isinstance(algo, str):
            rates[algo.strip().lower()] = _rate(_section(p, "poolStats").get("poolHashrate"))
            connected[algo.strip().lower()] = _count(_section(p, "poolStats").get("connectedMiners"))

    fees = [f for p in entries if (f := _fee(p.get("poolFeePercent"))) is not None]
    schemes: list[str] = []
    for p in entries:
        for name in _payout(_section(p, "paymentProcessing").get("payoutScheme")):
            if name not in schemes:
                schemes.append(name)
    heights = [
        h for p in entries if (h := _count(_section(p, "networkStats").get("blockHeight"))) is not None
    ]
    times = [t for p in entries if (t := _when(p.get("lastPoolBlockTime"))) is not None]

    return PoolProbe(
        ok=True,
        miners=total("poolStats", "connectedMiners"),
        workers=total("poolStats", "connectedWorkers"),
        miners_by_algo=PoolCounts(
            randomx=connected.get("randomx"), progpow=connected.get("progpow"), cuckoo=None
        ),
        hashrate=PoolHashrate(
            randomx=rates.get("randomx"), progpow=rates.get("progpow"), cuckoo=None
        ),
        fee_percent=max(fees) if fees else None,
        payout=schemes,
        last_block_at=max(times) if times else None,
        chain_height=max(heights) if heights else None,
    )


def _enrich_minefleet(probe: PoolProbe, bodies: list[Any]) -> PoolProbe:
    """Height of the newest block either Epic pool found, from `/blocks` (newest first).
    Orphaned blocks are not blocks the pool found. A failed fetch leaves the probe as is."""
    best: tuple[int, datetime | None] | None = None
    for body in bodies:
        if not isinstance(body, list):
            continue
        for block in body:
            if not isinstance(block, dict) or block.get("status") == "orphaned":
                continue
            height = _count(block.get("blockHeight"))
            if height is not None and (best is None or height > best[0]):
                best = (height, _when(block.get("created")))
    if best is None:
        return probe
    update: dict[str, Any] = {"last_block_height": best[0]}
    if best[1] is not None:
        update["last_block_at"] = best[1]
    return probe.model_copy(update=update)


# ----------------------------------------------------------------- block readers
#
# What each pool lists of the blocks it found. Only the height and the algorithm are
# required; the hash, when given, lets the collector tell the pool's block from another
# block at the same height. A row that is not a block is skipped, never guessed at.

#: How the pools name the algorithms, lower-cased, to the three keys used everywhere.
ALGO_NAMES = {
    "randomx": "randomx", "randomepic": "randomx", "rx": "randomx",
    "progpow": "progpow", "pp": "progpow",
    "cuckoo": "cuckoo", "cuckatoo": "cuckoo", "cuckaroo": "cuckoo", "cuckoo29": "cuckoo",
}


def _algo(value: Any) -> str | None:
    return ALGO_NAMES.get(value.strip().lower()) if isinstance(value, str) else None


def _hash(value: Any) -> str | None:
    if isinstance(value, str) and len(value) == 64:
        try:
            int(value, 16)
        except ValueError:
            return None
        return value.lower()
    return None


def _block(height: Any, algo: str | None, *, hash: Any = None, orphaned: bool = False, found_at: Any = None) -> PoolBlock | None:
    """One claimed block. The algorithm may be unknown (some pools do not say) only when
    the hash is given: the hash alone then decides whether the chain's block is theirs."""
    h = _count(height)
    if h is None or h == 0 or (algo is None and _hash(hash) is None):
        return None
    return PoolBlock(height=h, algo=algo, hash=_hash(hash), orphaned=orphaned, found_at=_when(found_at))


def _rows(body: Any, *keys: str) -> list[dict[str, Any]]:
    """The list of block rows, at the top level or under one of `keys`."""
    if isinstance(body, dict):
        for key in keys:
            if isinstance(body.get(key), list):
                body = body[key]
                break
    return [r for r in body if isinstance(r, dict)] if isinstance(body, list) else []


def _blocks_iniaku(body: Any) -> list[PoolBlock]:
    """epic.iniaku.my.id `/pool/chart-data`: `blocks` of the last ~25 h (height, ts_ms,
    algo, maturity). No hash. `maturity: orphaned` marks a block another one replaced."""
    out = []
    for r in _rows(body, "blocks"):
        ms = _as_int(r.get("ts_ms"))
        b = _block(r.get("height"), _algo(r.get("algo")), orphaned=r.get("maturity") == "orphaned", found_at=ms // 1000 if ms else None)
        if b:
            out.append(b)
    return out


def _blocks_epicpool(body: Any) -> list[PoolBlock]:
    """epicpool.io `/api/v1/pool/blocks`: `items` (height, hash, algo, found_at, status)."""
    out = []
    for r in _rows(body, "items"):
        b = _block(r.get("height"), _algo(r.get("algo")), hash=r.get("hash"), orphaned=r.get("status") == "orphaned", found_at=r.get("found_at"))
        if b:
            out.append(b)
    return out


def _blocks_miningcore(algo: str) -> Callable[[Any], list[PoolBlock]]:
    """Miningcore `/api/pools/<id>/blocks`: a bare list (blockHeight, hash, status,
    created), one pool id per algorithm, so the algorithm comes from the route."""

    def read(body: Any) -> list[PoolBlock]:
        out = []
        for r in _rows(body):
            b = _block(r.get("blockHeight"), algo, hash=r.get("hash"), orphaned=r.get("status") == "orphaned", found_at=r.get("created"))
            if b:
                out.append(b)
        return out

    return read


# ------------------------------------------------- readers added 2026-12-02
#
# The pools miningpoolstats.stream listed for Epic Cash on 2 Dec 2026 beyond the first three.
# Recorded responses: tests/test_pool_probe_more.py. xdagreef.org has no Epic API (its Epic
# host serves another site's certificate); epicmine.io's API has failed since mid-November.


def _algo_counts(per: dict[str, Any], key: str) -> PoolCounts:
    return PoolCounts(**{a: _count(_section(per, a).get(key)) if a in per else None for a in ("randomx", "progpow", "cuckoo")})


def _algo_rates(per: dict[str, Any], key: str = "hashrate") -> PoolHashrate:
    return PoolHashrate(**{a: _rate(_section(per, a).get(key)) if a in per else None for a in ("randomx", "progpow", "cuckoo")})


def _read_veinpool(payload: dict[str, Any]) -> PoolProbe:
    """veinpool.fr, `GET /api/pools/epic1` (Miningcore, extended): `pool.algoStats` has
    hashrate, miners and workers per algorithm, the SOLO side included. `poolStats` is the
    whole pool, its hashrate the ProgPow figure only, so it is not used for hashrate."""
    pool = payload.get("pool")
    if not isinstance(pool, dict) or not isinstance(pool.get("algoStats"), dict):
        raise Unreadable("no pool.algoStats in response (wrong path?)")
    per = {str(k).lower(): v for k, v in pool["algoStats"].items() if isinstance(v, dict)}
    stats = _section(pool, "poolStats")
    schemes = list(_section(_section(pool, "paymentProcessing"), "extra").get("schemes") or {}) or _section(pool, "paymentProcessing").get("payoutScheme")
    return PoolProbe(
        ok=True,
        miners=_count(stats.get("connectedMiners")),
        workers=_count(stats.get("connectedWorkers")),
        miners_by_algo=_algo_counts(per, "miners"),
        hashrate=_algo_rates(per),
        fee_percent=_fee(pool.get("poolFeePercent")),
        payout=_payout(schemes),
        last_block_at=_when(pool.get("lastPoolBlockTime")),
        chain_height=_count(_section(pool, "networkStats").get("blockHeight")),
    )


def _read_kobold(payload: dict[str, Any]) -> PoolProbe:
    """koboldpool.com, `GET /api/epic/stats`: `algos` per algorithm (hashrate in H/s,
    Cuckoo in graphs/s, the figure miningpoolstats shows; not `hashrate_averaged`), and the
    connected miners as a list, each with its workers."""
    algos = payload.get("algos")
    if not isinstance(algos, dict) or not algos:
        raise Unreadable("no algos in response (wrong path?)")
    per = {str(k).lower(): v for k, v in algos.items() if isinstance(v, dict)}
    miners = payload.get("miners")
    rows = [m for m in miners if isinstance(m, dict)] if isinstance(miners, list) else None
    workers = sum(len(m.get("workers") or []) for m in rows) if rows is not None else None
    return PoolProbe(
        ok=True,
        miners=len(rows) if rows is not None else None,
        workers=workers,
        miners_by_algo=_algo_counts(per, "miners"),
        hashrate=_algo_rates(per),
        fee_percent=_fee(payload.get("fee_percent")),
        chain_height=_count(payload.get("height")),
    )


RPLANT_POOLS = {"randomx": "epic-randomx", "progpow": "epic-progpow", "cuckoo": "epic-cuckoo"}


def _read_rplant(payload: dict[str, Any]) -> PoolProbe:
    """pool.rplant.xyz, `GET /api/stats` (every coin it mines): Epic is three pools,
    `epic-randomx`, `epic-progpow`, `epic-cuckoo`. Proportional payout, with a solo fee."""
    pools = payload.get("pools")
    if not isinstance(pools, dict):
        raise Unreadable("no pools in response (wrong path?)")
    per = {a: pools[n] for a, n in RPLANT_POOLS.items() if isinstance(pools.get(n), dict)}
    if not per:
        raise Unreadable("no epic-* pool in response")
    def stat(a: str, k: str) -> int | None:
        return _count(_section(per[a], "poolStats").get(k)) if a in per else None

    def known(k: str) -> list[int]:
        return [v for a in per if (v := stat(a, k)) is not None]

    fees = [f for e in per.values() if (f := _fee(e.get("fee"))) is not None]
    modes = _payout([e.get("paymentMode") for e in per.values() if isinstance(e.get("paymentMode"), str)])
    if any(e.get("feeSolo") is not None for e in per.values()):
        modes = modes + ["SOLO"] if "SOLO" not in modes else modes
    heights = known("networkBlocks")
    return PoolProbe(
        ok=True,
        miners=sum(known("minerCount")) if known("minerCount") else None,
        workers=sum(known("workerCount")) if known("workerCount") else None,
        miners_by_algo=PoolCounts(**{a: stat(a, "minerCount") for a in ("randomx", "progpow", "cuckoo")}),
        hashrate=PoolHashrate(**{a: _rate(per[a].get("hashrate")) if a in per else None for a in ("randomx", "progpow", "cuckoo")}),
        fee_percent=max(fees) if fees else None,
        payout=modes,
        chain_height=max(heights) if heights else None,
    )


def _read_poolpay(payload: dict[str, Any]) -> PoolProbe:
    """epic.pool-pay.com, `GET /api/stats` (a cryptonote-nodejs-pool fork). `pool.hashrate`
    adds the algorithms together, so only `pool.hashrateByAlgo` is used. Miners and workers
    are the whole pool's. Proportional payout plus solo, one fee each."""
    pool = payload.get("pool")
    config = _section(payload, "config")
    if not isinstance(pool, dict) or not config:
        raise Unreadable("no pool/config in response (wrong path?)")
    per = {str(k).lower(): {"hashrate": v} for k, v in (pool.get("hashrateByAlgo") or {}).items()}
    found = _section(pool, "stats").get("lastBlockFound")
    ms = _as_int(found)
    mine = [b for b in _blocks_poolpay(payload) if not b.orphaned]
    return PoolProbe(
        last_block_height=max((b.height for b in mine), default=None),
        ok=True,
        miners=_count(pool.get("miners")),
        workers=_count(pool.get("workers")),
        hashrate=_algo_rates(per) if per else None,
        fee_percent=_fee(config.get("fee")),
        payout=["PROP", "SOLO"] if config.get("soloFee") is not None else ["PROP"],
        last_block_at=_when(ms // 1000 if ms else None),
        chain_height=_count(_section(payload, "network").get("height")),
    )


def _read_rabid(payload: dict[str, Any]) -> PoolProbe:
    """pool.rabidmining.com, `GET /api/pool/epic/summary`: `algos` per algorithm (the
    current hashrate, `miners_active`, `workers_active`), the fee, the scheme as a phrase."""
    algos = payload.get("algos")
    if not isinstance(algos, dict) or not algos:
        raise Unreadable("no algos in response (wrong path?)")
    per = {str(k).lower(): v for k, v in algos.items() if isinstance(v, dict)}
    config = _section(payload, "config")
    scheme = str(config.get("scheme") or "").upper()
    counts = _algo_counts(per, "miners_active")
    known = [v for v in (counts.randomx, counts.progpow, counts.cuckoo) if v is not None]
    work = [v for a in per if (v := _count(per[a].get("workers_active"))) is not None]
    mine = [b for b in _blocks_rabid(payload) if not b.orphaned]
    last = max(mine, key=lambda b: b.height) if mine else None
    return PoolProbe(
        last_block_height=last.height if last else None,
        last_block_at=last.found_at if last else None,
        ok=True,
        miners=sum(known) if known else None,
        workers=sum(work) if work else None,
        miners_by_algo=counts,
        hashrate=_algo_rates(per),
        fee_percent=_fee(config.get("fee_pct")),
        payout=[w for w in ("PPLNS", "PROP", "SOLO") if w in scheme],
        chain_height=_count(_section(payload, "node").get("height")),
    )


def _blocks_veinpool(body: Any) -> list[PoolBlock]:
    """Miningcore blocks without an algorithm: the hash decides."""
    return [b for r in _rows(body) if (b := _block(r.get("blockHeight"), None, hash=r.get("hash"), orphaned=r.get("status") == "orphaned", found_at=r.get("created")))]


def _blocks_kobold(body: Any) -> list[PoolBlock]:
    """`/api/epic/blocks`: `id` is the block hash; no algorithm, so the hash decides."""
    bad = {"orphaned", "orphan", "rejected", "lost"}
    return [b for r in _rows(body, "blocks") if (b := _block(r.get("height"), None, hash=r.get("id"), orphaned=str(r.get("status")).lower() in bad, found_at=r.get("ts")))]


def _blocks_rplant(algo: str) -> Callable[[Any], list[PoolBlock]]:
    """The first event of `/api2/poolminer2/<pool>/0/0`: `blocks` as strings
    `hash:tx:height:miner.worker:time:status:...`, status ORPHAN for an orphan."""

    def read(body: Any) -> list[PoolBlock]:
        out = []
        for row in (body.get("blocks") if isinstance(body, dict) else None) or []:
            f = row.split(":") if isinstance(row, str) else []
            if len(f) >= 6 and (b := _block(f[2], algo, hash=f[0], orphaned=f[5].upper().startswith("ORPHAN"), found_at=f[4])):
                out.append(b)
        return out

    return read


def _blocks_poolpay(body: Any) -> list[PoolBlock]:
    """`pool.blocks` in `/api/stats`: a flat list, block string then height. The string is
    `mode:login:hash:time:difficulty:shares:orphaned[:reward]`, orphaned "1". No algorithm."""
    flat = _section(body, "pool").get("blocks") if isinstance(body, dict) else None
    out = []
    if isinstance(flat, list):
        for text, height in zip(flat[0::2], flat[1::2]):
            f = text.split(":") if isinstance(text, str) else []
            if len(f) >= 7 and (b := _block(height, None, hash=f[2], orphaned=f[6] == "1", found_at=f[3])):
                out.append(b)
    return out


def _blocks_rabid(body: Any) -> list[PoolBlock]:
    """`blocks` in the summary: algorithm, hash, status matured/orphaned/lost."""
    return [b for r in _rows(body, "blocks") if (b := _block(r.get("height"), _algo(r.get("algo")), hash=r.get("hash"), orphaned=r.get("status") in ("orphaned", "lost"), found_at=r.get("found_unix")))]


# ------------------------------------------------- the pools' own history


def _hist_iniaku(body: Any) -> list[tuple[str, int, float, int | None]]:
    out: list[tuple[str, int, float, int | None]] = []
    for r in _rows(body, "buckets"):
        a, ms = _algo(r.get("algo")), _as_int(r.get("ts_ms"))
        v = (_graphs if a == "cuckoo" else _rate)(r.get("hashrate_hps"))
        if a and ms and v is not None:
            out.append((a, ms // 1000, v, None))
    return out


def _hist_epicpool(algo: str) -> Callable[[Any], list[tuple[str, int, float, int | None]]]:
    def read(body: Any) -> list[tuple[str, int, float, int | None]]:
        out: list[tuple[str, int, float, int | None]] = []
        for r in _rows(body, "points"):
            t, v = _when(r.get("t")), (_graphs if algo == "cuckoo" else _rate)(r.get("hashrate"))
            if t and v is not None:
                out.append((algo, int(t.timestamp()), v, None))
        return out

    return read


def _hist_miningcore(algo: str) -> Callable[[Any], list[tuple[str, int, float, int | None]]]:
    """Miningcore `/performance`: `stats` (created, poolHashrate, connectedMiners); for a
    pool id that mines one algorithm."""

    def read(body: Any) -> list[tuple[str, int, float, int | None]]:
        out = []
        for r in _rows(body, "stats"):
            t, v = _when(r.get("created")), _rate(r.get("poolHashrate"))
            if t and v is not None:
                out.append((algo, int(t.timestamp()), v, _count(r.get("connectedMiners"))))
        return out

    return read


def _hist_rabid(body: Any) -> list[tuple[str, int, float, int | None]]:
    out: list[tuple[str, int, float, int | None]] = []
    for r in _rows(body, "points"):
        t = _as_int(r.get("ts"))
        for a in ("randomx", "progpow", "cuckoo"):
            v = _rate(r.get("hashrate_" + a))
            if t and v is not None:
                out.append((a, t, v, None))
    return out


ADAPTERS: dict[str, PoolAdapter] = {
    "iniaku": PoolAdapter(
        path="/api/pool/stats",
        read=_read_iniaku,
        blocks=(BlockRoute("/pool/chart-data", _blocks_iniaku),),
        history=(HistoryRoute("/pool/chart-data", _hist_iniaku),),
    ),
    "epicpool": PoolAdapter(
        path="/api/v1/pool/summary",
        read=_read_epicpool,
        blocks=(BlockRoute("/api/v1/pool/blocks?limit=100", _blocks_epicpool),),
        history=tuple(HistoryRoute(f"/api/v1/pool/hashrate?algo={a}", _hist_epicpool(a)) for a in ("randomx", "progpow", "cuckoo")),
    ),
    "minefleet": PoolAdapter(
        path="/api/pools",
        read=_read_minefleet,
        extra_paths=(
            "/api/pools/epic-pplns/blocks?page=0&pageSize=5",
            "/api/pools/epic-cpu-pplns/blocks?page=0&pageSize=5",
        ),
        enrich=_enrich_minefleet,
        # ~160 ProgPow blocks a day: two pages cover the day
        blocks=(
            BlockRoute("/api/pools/epic-pplns/blocks?page=0&pageSize=100", _blocks_miningcore("progpow")),
            BlockRoute("/api/pools/epic-pplns/blocks?page=1&pageSize=100", _blocks_miningcore("progpow")),
            BlockRoute("/api/pools/epic-cpu-pplns/blocks?page=0&pageSize=100", _blocks_miningcore("randomx")),
        ),
        history=(
            HistoryRoute("/api/pools/epic-pplns/performance", _hist_miningcore("progpow")),
            HistoryRoute("/api/pools/epic-cpu-pplns/performance", _hist_miningcore("randomx")),
        ),
    ),
    "veinpool": PoolAdapter(
        path="/api/pools/epic1",
        read=_read_veinpool,
        blocks=(BlockRoute("/api/pools/epic1/blocks?page=0&pageSize=100", _blocks_veinpool),),
        # `poolHashrate` there is the ProgPow side, as in `poolStats`
        history=(HistoryRoute("/api/pools/epic1/performance", _hist_miningcore("progpow")),),
    ),
    "kobold": PoolAdapter(
        path="/api/epic/stats",
        read=_read_kobold,
        blocks=(BlockRoute("/api/epic/blocks?limit=200", _blocks_kobold),),
    ),
    "rplant": PoolAdapter(
        path="/api/stats",
        read=_read_rplant,
        blocks=tuple(BlockRoute(f"/api2/poolminer2/{n}/0/0", _blocks_rplant(a), stream=True) for a, n in RPLANT_POOLS.items()),
    ),
    "poolpay": PoolAdapter(path="/api/stats", read=_read_poolpay, blocks=(BlockRoute("/api/stats", _blocks_poolpay),)),
    "rabid": PoolAdapter(
        path="/api/pool/epic/summary",
        read=_read_rabid,
        blocks=(BlockRoute("/api/pool/epic/summary", _blocks_rabid),),
        history=(HistoryRoute("/api/pool/epic/history", _hist_rabid),),
    ),
}


# ----------------------------------------------------------------------- parser


def _unreadable(message: str) -> PoolProbe:
    return PoolProbe(ok=False, reason=Reason.BAD_RESPONSE, error=message)


def parse_pool_stats(payload: Any, adapter: PoolAdapter) -> PoolProbe:
    """Turn one stats response into the shared probe result.

    Separate from the request so every reader can be tested against a real recorded
    payload without a network call. Never raises: a reader that trips over a shape it
    did not expect is a bad response from that pool, not a crash in the sweep.
    """
    if not isinstance(payload, dict):
        return _unreadable("response was not an object")
    try:
        probe = adapter.read(payload)
    except Unreadable as exc:
        return _unreadable(str(exc))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        return _unreadable(f"stats in an unexpected shape ({type(exc).__name__})")
    if probe.hashrate is not None and probe.hashrate.is_empty:
        probe = probe.model_copy(update={"hashrate": None})
    return probe


async def probe_pool(
    client: httpx.AsyncClient,
    resolved: Resolved,
    adapter_name: str | None,
    *,
    timeout: float | None = None,
) -> PoolProbe:
    """One GET against the pool's stats endpoint.

    No TLS retry, unlike the node probe. A node with a bad certificate is still
    serving the chain and is worth reporting as reachable; a pool with a bad
    certificate is a pool whose miners cannot reach it either, so there is nothing
    to be generous about.
    """
    adapter = ADAPTERS.get(adapter_name or "")
    if adapter is None:
        # A registry entry naming an adapter that does not exist is a deployment
        # mistake, and it must not read as the pool being down.
        return PoolProbe(
            ok=False,
            reason=Reason.BAD_RESPONSE,
            error=f"no adapter named {adapter_name!r}",
        )

    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        response = await client.get(
            pinned_url(resolved, adapter.path),
            headers={"host": resolved.hostname, "accept": "application/json"},
            extensions={"sni_hostname": resolved.hostname},
            # Its own budget, not the node probe's. A pool's stats route is a web app
            # computing an aggregate, often behind a CDN, and a slow answer is still an
            # answer: one pool's successes ran 2.5 s on the median and 5.6 s at worst,
            # so a 4 s limit was recording one check in five as an outage.
            timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
        )
    except Exception as exc:  # noqa: BLE001 - every failure mode becomes a Reason
        reason, message = classify_http_error(exc)
        return PoolProbe(ok=False, reason=reason, error=message)

    latency_ms = int((loop.time() - start) * 1000)

    if response.status_code == 429:
        return PoolProbe(
            ok=False,
            latency_ms=latency_ms,
            http_status=429,
            reason=Reason.RATE_LIMITED,
            error="rate limited",
        )
    if response.status_code >= 400:
        return PoolProbe(
            ok=False,
            latency_ms=latency_ms,
            http_status=response.status_code,
            reason=Reason.BAD_RESPONSE,
            error=f"HTTP {response.status_code}",
        )

    try:
        payload = response.json()
    except ValueError:
        return PoolProbe(
            ok=False,
            latency_ms=latency_ms,
            http_status=response.status_code,
            reason=Reason.BAD_RESPONSE,
            error="response was not JSON",
        )

    probe = parse_pool_stats(payload, adapter)
    if probe.ok and adapter.enrich is not None and adapter.extra_paths:
        bodies: list[Any] = []
        for extra in adapter.extra_paths:
            try:
                extra_response = await client.get(
                    pinned_url(resolved, extra),
                    headers={"host": resolved.hostname, "accept": "application/json"},
                    extensions={"sni_hostname": resolved.hostname},
                    timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
                )
                bodies.append(extra_response.json() if extra_response.status_code < 400 else None)
            except Exception:  # noqa: BLE001 - an extra is a bonus, never a failure
                bodies.append(None)
        try:
            probe = adapter.enrich(probe, bodies)
        except Exception:  # noqa: BLE001
            pass
    return probe.model_copy(
        update={"latency_ms": latency_ms, "http_status": response.status_code}
    )


async def fetch_pool_blocks(
    client: httpx.AsyncClient,
    resolved: Resolved,
    adapter_name: str | None,
    *,
    timeout: float | None = None,
) -> list[PoolBlock] | None:
    """The blocks a pool lists as found, from every block route of its adapter.

    None when the adapter has no block routes or every route failed: "unknown", which the
    collector keeps apart from an empty list ("this pool found nothing lately"). One
    failing route of several costs only its own rows.
    """
    adapter = ADAPTERS.get(adapter_name or "")
    if adapter is None or not adapter.blocks:
        return None
    found: list[PoolBlock] = []
    answered = False
    for route in adapter.blocks:
        try:
            body = await (_first_event(client, resolved, route.path, timeout) if route.stream else _get_json(client, resolved, route.path, timeout))
            if body is None:
                continue
            found.extend(route.read(body))
            answered = True
        except Exception:  # noqa: BLE001 - a failed route is a gap, never a crash
            continue
    return found if answered else None


async def _get_json(client: httpx.AsyncClient, resolved: Resolved, path: str, timeout: float | None) -> Any:
    response = await client.get(
        pinned_url(resolved, path),
        headers={"host": resolved.hostname, "accept": "application/json"},
        extensions={"sni_hostname": resolved.hostname},
        timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
    )
    return response.json() if response.status_code < 400 else None


async def _first_event(client: httpx.AsyncClient, resolved: Resolved, path: str, timeout: float | None, limit: int = 4 << 20) -> Any:
    """The first `data:` event of a server-sent event stream, decoded; the connection is
    closed as soon as it is in. None when the stream ends first or runs past `limit`."""
    async with client.stream(
        "GET",
        pinned_url(resolved, path),
        headers={"host": resolved.hostname, "accept": "text/event-stream"},
        extensions={"sni_hostname": resolved.hostname},
        timeout=httpx.USE_CLIENT_DEFAULT if timeout is None else timeout,
    ) as response:
        if response.status_code >= 400:
            return None
        seen = 0
        async for line in response.aiter_lines():
            seen += len(line)
            if line.startswith("data:"):
                import json

                return json.loads(line[5:].strip())
            if seen > limit:
                return None
    return None


async def fetch_pool_history(
    client: httpx.AsyncClient,
    resolved: Resolved,
    adapter_name: str | None,
    *,
    timeout: float | None = None,
) -> list[tuple[str, int, float, int | None]]:
    """The pool's own recent past from every history route of its adapter; empty when it
    publishes none or none answered."""
    adapter = ADAPTERS.get(adapter_name or "")
    points: list[tuple[str, int, float, int | None]] = []
    for route in adapter.history if adapter else ():
        try:
            body = await _get_json(client, resolved, route.path, timeout)
            if body is not None:
                points.extend(route.read(body))
        except Exception:  # noqa: BLE001 - history is a bonus, never a failure
            continue
    return points
