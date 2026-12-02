"""Mining: who mines Epic, with what, and who finds the blocks.

The pool probes (probes.pool) answer "is this pool up, and what does it say now". This
module keeps what they say over time and checks it against the chain, so the status page,
the explorer and anyone else can read one set of mining figures from one place:

* **History.** Every pool probe is folded into a ten-minute bucket per algorithm
  (`pool_series`): hashrate and miners, averaged. Nothing else can rebuild this; pools
  publish a day of their own past at most.
* **The newest figures.** The last probe and the last good one per pool (`pool_latest`),
  so a pool that stops answering shows its last good figures as stale instead of nothing,
  across restarts too.
* **Who found the blocks.** Each pool's own list of the blocks it found is read on a
  slower cadence (`pool_blocks`). Those are claims. The chain's headers, which the chain
  tracker already keeps, are copied into `mined_blocks` before their window trims them,
  and a block is credited to a pool only when the header at that height confirms the
  claim: same algorithm, same hash where the pool gives one, not marked orphaned by the
  pool, and no other pool with an equal claim. A share is then a count of real blocks,
  and the blocks nobody claims are what the miners outside the listed pools found.

Units follow `PoolHashrate`: per algorithm, never a total; H/s, Cuckoo in graphs/s.

What this cannot do: discover pools. Each pool is an entry in config/targets.toml with a
reader in probes.pool; miningpoolstats.stream is the reference for which pools exist, but
its data sits behind bot protection and is not read by this service.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

from .db import Database, parse_iso
from .models import Chain, Kind, PoolBlock, PoolProbe, Target
from .probes.pool import CUCKOO_DIFF_PER_GRAPH

ALGOS = ("randomx", "progpow", "cuckoo")
#: How a header's `proof` names each algorithm.
PROOF_ALGO = {"RandomX": "randomx", "ProgPow": "progpow", "Cuckoo": "cuckoo"}
#: The key of each algorithm in a header's `total_difficulty` (Cuckoo is Cuckatoo31).
DIFF_KEY = {"randomx": "randomx", "progpow": "progpow", "cuckoo": "cuckatoo"}
#: Fewer blocks of an algorithm than this in the window and no estimate is given.
MIN_BLOCKS = 10
#: Headers read for the estimate: the window's blocks and the one before the first.
HEADERS_READ = 1700
BUCKET_S = 600
#: History ranges: span and the width of one point.
RANGES = {"24h": (86_400, 600), "7d": (7 * 86_400, 3_600), "30d": (30 * 86_400, 14_400)}
WINDOW_S = 86_400
STALE_AFTER_S = 600
DOWN_AFTER_S = 86_400
SERIES_KEEP_S = 400 * 86_400
CLAIMS_KEEP_S = 3 * 86_400
BLOCKS_KEEP_S = 120 * 86_400


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _iso_ts(ts: int | float | None) -> str | None:
    return _iso(datetime.fromtimestamp(ts, UTC)) if ts else None


class Mining:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._fix_data()

    def _fix_data(self) -> None:
        """One-off corrections to what was recorded, each once (`data_fixes`).

        `cuckoo-graphs` (2026-12-02): IniAku's and Epic Pool's Cuckoo figures were stored
        as they report them, difficulty a second, until their readers converted them to
        graphs a second (probes.pool.CUCKOO_DIFF_PER_GRAPH). Their stored Cuckoo history
        and last good figures are divided by the same factor.
        """
        name = "cuckoo-graphs"
        with self.db.tx() as conn:
            if conn.execute("SELECT 1 FROM data_fixes WHERE name = ?", (name,)).fetchone():
                return
            ids = [r[0] for r in conn.execute("SELECT id FROM targets WHERE adapter IN ('iniaku', 'epicpool')")]
            for tid in ids:
                conn.execute("UPDATE pool_series SET hashrate_sum = hashrate_sum / ? WHERE target_id = ? AND algo = 'cuckoo'", (CUCKOO_DIFF_PER_GRAPH, tid))
                conn.execute("UPDATE pool_series_ext SET hashrate = hashrate / ? WHERE target_id = ? AND algo = 'cuckoo'", (CUCKOO_DIFF_PER_GRAPH, tid))
                row = conn.execute("SELECT last_ok_json FROM pool_latest WHERE target_id = ?", (tid,)).fetchone()
                if row and row[0]:
                    doc = json.loads(row[0])
                    rates = doc.get("hashrate") or {}
                    if isinstance(rates.get("cuckoo"), (int, float)):
                        rates["cuckoo"] = rates["cuckoo"] / CUCKOO_DIFF_PER_GRAPH
                        conn.execute("UPDATE pool_latest SET last_ok_json = ? WHERE target_id = ?", (json.dumps(doc), tid))
            conn.execute("INSERT INTO data_fixes (name, applied_at) VALUES (?, ?)", (name, _iso(datetime.now(UTC))))

    # ------------------------------------------------------------------ writing

    def record_probe(self, target_id: int, probe: PoolProbe, at: datetime | None = None) -> None:
        """One real pool probe: its latest state, and, when good, its bucket of history."""
        now = at or datetime.now(UTC)
        stamp = _iso(now)
        with self.db.tx() as conn:
            if probe.ok:
                conn.execute(
                    """
                    INSERT INTO pool_latest (target_id, checked_at, ok, error, last_ok_at, last_ok_json)
                    VALUES (?,?,1,NULL,?,?)
                    ON CONFLICT (target_id) DO UPDATE SET checked_at = excluded.checked_at, ok = 1,
                        error = NULL, last_ok_at = excluded.last_ok_at, last_ok_json = excluded.last_ok_json
                    """,
                    (target_id, stamp, stamp, probe.model_dump_json(exclude={"latency_ms", "http_status"})),
                )
                bucket = int(now.timestamp()) // BUCKET_S * BUCKET_S
                rates = probe.hashrate
                counts = probe.miners_by_algo
                rows = []
                for algo in ALGOS:
                    rate = getattr(rates, algo) if rates else None
                    miners = getattr(counts, algo) if counts else None
                    if rate is None and miners is None:
                        continue
                    rows.append((target_id, bucket, algo, rate or 0.0, int(rate is not None), miners or 0, int(miners is not None)))
                conn.executemany(
                    """
                    INSERT INTO pool_series (target_id, bucket, algo, hashrate_sum, hashrate_n, miners_sum, miners_n)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT (target_id, bucket, algo) DO UPDATE SET
                        hashrate_sum = hashrate_sum + excluded.hashrate_sum, hashrate_n = hashrate_n + excluded.hashrate_n,
                        miners_sum = miners_sum + excluded.miners_sum, miners_n = miners_n + excluded.miners_n
                    """,
                    rows,
                )
            else:
                conn.execute(
                    """
                    INSERT INTO pool_latest (target_id, checked_at, ok, error) VALUES (?,?,0,?)
                    ON CONFLICT (target_id) DO UPDATE SET checked_at = excluded.checked_at, ok = 0, error = excluded.error
                    """,
                    (target_id, stamp, probe.error or probe.reason.value),
                )

    def record_claims(self, target_id: int, blocks: list[PoolBlock]) -> None:
        """The blocks one pool lists as found. Upserted: a block the pool later marks
        orphaned is updated in place."""
        seen = _iso(datetime.now(UTC))
        with self.db.tx() as conn:
            conn.executemany(
                """
                INSERT INTO pool_blocks (target_id, height, algo, hash, orphaned, found_at, seen_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT (target_id, height) DO UPDATE SET algo = excluded.algo,
                    hash = COALESCE(excluded.hash, hash), orphaned = excluded.orphaned,
                    found_at = COALESCE(excluded.found_at, found_at), seen_at = excluded.seen_at
                """,
                [(target_id, b.height, b.algo, b.hash, int(b.orphaned), _iso(b.found_at), seen) for b in blocks],
            )

    def record_history(self, target_id: int, points: list[tuple[str, int, float, int | None]]) -> None:
        """What the pool publishes of its own past, averaged into our buckets."""
        acc: dict[tuple[int, str], list[float]] = {}
        for algo, t, rate, miners in points:
            if algo not in ALGOS:
                continue
            a = acc.setdefault((t // BUCKET_S * BUCKET_S, algo), [0.0, 0, 0.0, 0])
            a[0] += rate
            a[1] += 1
            if miners is not None:
                a[2] += miners
                a[3] += 1
        with self.db.tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO pool_series_ext (target_id, bucket, algo, hashrate, miners) VALUES (?,?,?,?,?)",
                [(target_id, b, algo, v[0] / v[1], v[2] / v[3] if v[3] else None) for (b, algo), v in acc.items()],
            )
            conn.execute("DELETE FROM pool_series_ext WHERE bucket < ?", (int(time.time()) - SERIES_KEEP_S,))

    def last_found(self, target_id: int) -> tuple[int, datetime] | None:
        """The newest block the chain credits to this pool: the board's "last block" for a
        pool whose stats document does not carry one."""
        row = self.db.conn.execute(
            "SELECT height, mined_at FROM mined_blocks WHERE pool_id = ? ORDER BY height DESC LIMIT 1", (target_id,)
        ).fetchone()
        return (int(row["height"]), datetime.fromtimestamp(int(row["mined_at"]), UTC)) if row else None

    def sync_chain(self, chain: Chain) -> int:
        """Copy the chain's stored headers into `mined_blocks` and credit each block to the
        pool whose claim it confirms. Run after every claims read and chain sync; cheap,
        since it only touches the header window. Returns the number of blocks credited."""
        with self.db.tx() as conn:
            headers = conn.execute("SELECT height, hash, proof, mined_at FROM headers WHERE chain = ?", (chain.value,)).fetchall()
            if not headers:
                return 0
            low = min(int(h["height"]) for h in headers)
            claims: dict[int, list[Any]] = {}
            for c in conn.execute(
                """
                SELECT b.target_id, b.height, b.algo, b.hash, b.orphaned FROM pool_blocks b
                  JOIN targets t ON t.id = b.target_id WHERE t.chain = ? AND b.height >= ?
                """,
                (chain.value, low),
            ):
                claims.setdefault(int(c["height"]), []).append(c)
            credited = 0
            rows = []
            for h in headers:
                algo = PROOF_ALGO.get(h["proof"] or "")
                mined = parse_iso(h["mined_at"])
                pool = self._credit(claims.get(int(h["height"]), []), algo, h["hash"])
                credited += pool is not None
                rows.append((chain.value, int(h["height"]), h["hash"], algo, int(mined.timestamp()) if mined else 0, pool))
            # A replaced block takes its height's row with it, credit included.
            conn.executemany(
                """
                INSERT INTO mined_blocks (chain, height, hash, algo, mined_at, pool_id) VALUES (?,?,?,?,?,?)
                ON CONFLICT (chain, height) DO UPDATE SET hash = excluded.hash, algo = excluded.algo,
                    mined_at = excluded.mined_at, pool_id = excluded.pool_id
                """,
                rows,
            )
            now = int(time.time())
            conn.execute("DELETE FROM mined_blocks WHERE chain = ? AND mined_at < ?", (chain.value, now - BLOCKS_KEEP_S))
            conn.execute("DELETE FROM pool_blocks WHERE seen_at < ?", (_iso_ts(now - CLAIMS_KEEP_S),))
            conn.execute("DELETE FROM pool_series WHERE bucket < ?", (now - SERIES_KEEP_S,))
        return credited

    @staticmethod
    def _credit(claims: list[Any], algo: str | None, block_hash: str) -> int | None:
        """The one pool a block belongs to, or None. A claim counts when the algorithm
        matches, the pool has not marked it orphaned, and its hash (if it gave one) is the
        block's. Two pools claiming one height: the one whose hash matches; else nobody."""
        good = [
            c for c in claims
            if not c["orphaned"]
            and (c["hash"] == block_hash if c["algo"] is None else c["algo"] == algo and (c["hash"] is None or c["hash"] == block_hash))
        ]
        if len(good) > 1:
            good = [c for c in good if c["hash"] == block_hash]
        return int(good[0]["target_id"]) if len(good) == 1 else None

    # ------------------------------------------------------------------ reading

    def _pools(self, chain: Chain) -> list[Target]:
        return [t for t in self.db.targets() if t.kind is Kind.POOL and t.chain is chain]

    def snapshot(self, chain: Chain, *, icon_url: Any = None) -> dict[str, Any]:
        """`/api/v1/mining.json`: every pool's newest figures, state and 24-hour blocks."""
        now = int(time.time())
        since = now - WINDOW_S
        conn = self.db.conn
        net = {a: 0 for a in ALGOS}
        unclaimed = {a: 0 for a in ALGOS}
        per_pool: dict[int, dict[str, int]] = {}
        last_found: dict[tuple[int, str], tuple[int, int]] = {}
        for r in conn.execute("SELECT height, algo, mined_at, pool_id FROM mined_blocks WHERE chain = ? AND mined_at >= ?", (chain.value, since)):
            algo = r["algo"]
            if algo not in net:
                continue
            net[algo] += 1
            if r["pool_id"] is None:
                unclaimed[algo] += 1
            else:
                per_pool.setdefault(int(r["pool_id"]), {a: 0 for a in ALGOS})[algo] += 1
        for r in conn.execute(
            "SELECT pool_id, algo, MAX(height) AS h, MAX(mined_at) AS at FROM mined_blocks WHERE chain = ? AND pool_id IS NOT NULL GROUP BY pool_id, algo",
            (chain.value,),
        ):
            last_found[(int(r["pool_id"]), r["algo"])] = (int(r["h"]), int(r["at"]))
        latest = {int(r["target_id"]): r for r in conn.execute("SELECT * FROM pool_latest")}

        pools = []
        for t in self._pools(chain):
            assert t.id is not None
            row = latest.get(t.id)
            probe = PoolProbe.model_validate_json(row["last_ok_json"]) if row is not None and row["last_ok_json"] else None
            last_ok = parse_iso(row["last_ok_at"]) if row is not None else None
            if not t.adapter or t.adapter == "none":
                state = "unsupported"
            elif last_ok is None or now - last_ok.timestamp() > DOWN_AFTER_S:
                state = "down"
            elif row is not None and row["ok"] and now - last_ok.timestamp() <= STALE_AFTER_S:
                state = "ok"
            else:
                state = "stale"
            shown = probe if state in ("ok", "stale") else None
            blocks = per_pool.get(t.id, {a: 0 for a in ALGOS})
            algos: dict[str, Any] = {}
            for a in ALGOS:
                rate = getattr(shown.hashrate, a) if shown and shown.hashrate else None
                miners = getattr(shown.miners_by_algo, a) if shown and shown.miners_by_algo else None
                lf = last_found.get((t.id, a))
                if rate is None and miners is None and not blocks[a] and lf is None:
                    continue
                algos[a] = {
                    "hashrate": rate, "miners": miners, "workers": None,
                    "blocks_24h": blocks[a], "share_24h": round(blocks[a] / net[a], 4) if net[a] else 0.0,
                    "last_block": {"height": lf[0], "at": _iso_ts(lf[1])} if lf else None,
                }
            mine = [(h, at, a) for (pid, a), (h, at) in last_found.items() if pid == t.id]
            last = max(mine) if mine else None
            pools.append({
                "slug": t.slug, "name": t.operator or t.label or t.display_host, "url": f"https://{t.display_host}",
                "icon": icon_url(t) if icon_url else None,
                "state": state,
                "error": None if state == "ok" else ("no reader for this pool's API yet" if state == "unsupported" else (row["error"] if row is not None else "not checked yet")),
                "checked_at": row["checked_at"] if row is not None else None, "last_ok_at": _iso(last_ok),
                "fee_percent": shown.fee_percent if shown else None, "payout": shown.payout if shown else [],
                "miners": shown.miners if shown else None, "workers": shown.workers if shown else None,
                "last_block": {"height": last[0], "at": _iso_ts(last[1]), "algo": last[2]} if last else None,
                "algos": algos,
            })
        def weight(p: dict[str, Any]) -> tuple[int, int, float]:
            pp = p["algos"].get("progpow", {}).get("hashrate") or 0.0
            live = p["state"] in ("ok", "stale")
            return (int(live), sum(v["blocks_24h"] for v in p["algos"].values()), pp)
        pools.sort(key=weight, reverse=True)
        return {
            "generated_at": _iso_ts(now), "window_s": WINDOW_S,
            "network": {"blocks_24h": net, "unattributed_24h": unclaimed, "hashrate_estimate": self.network_rates(chain, since)},
            "pools": pools,
        }

    def network_rates(self, chain: Chain, since: int) -> dict[str, float | None]:
        """The whole network's hashrate per algorithm since `since`, from the headers alone:
        the work of that algorithm's blocks over the time they took. RandomX and ProgPow in
        H/s, Cuckoo in graphs/s.

        Each height belongs to one algorithm in advance, so from one block to the next only
        that algorithm's miners work: a block's solve time is its timestamp minus the one
        before it, whatever that one's algorithm, as the node's own retarget counts it. Its
        work is its target difficulty, the step in `total_difficulty` from the height before
        (every header adds every algorithm's current target). Cuckoo difficulty is turned
        into graphs with the Cuckatoo31 graph weight over the cycle length, as the readers do.
        """
        heads = {h.height: h for h in self.db.recent_headers(chain, HEADERS_READ)}
        work = {a: 0.0 for a in ALGOS}
        secs = {a: 0.0 for a in ALGOS}
        count = {a: 0 for a in ALGOS}
        for height, h in heads.items():
            prev = heads.get(height - 1)
            algo = PROOF_ALGO.get(h.proof or "")
            if prev is None or algo is None or h.mined_at.timestamp() < since:
                continue
            now_total = getattr(h.total_difficulty, DIFF_KEY[algo], None)
            before = getattr(prev.total_difficulty, DIFF_KEY[algo], None)
            if now_total is None or before is None or now_total <= before:
                continue
            work[algo] += now_total - before
            secs[algo] += (h.mined_at - prev.mined_at).total_seconds()
            count[algo] += 1
        out: dict[str, float | None] = {}
        for a in ALGOS:
            if count[a] < MIN_BLOCKS or secs[a] <= 0:
                out[a] = None
                continue
            rate = work[a] / secs[a]
            out[a] = rate / CUCKOO_DIFF_PER_GRAPH if a == "cuckoo" else rate
        return out

    def history(self, chain: Chain, rng: str) -> dict[str, Any]:
        """`/api/v1/mining/history.json`: hashrate, miners and blocks per pool per bucket."""
        span, step = RANGES[rng]
        now = int(time.time())
        t0 = (now - span) // step * step + step
        t = list(range(t0, now + 1, step))
        n = len(t)
        conn = self.db.conn
        order = [p["slug"] for p in self.snapshot(chain)["pools"]]
        targets = {x.id: x for x in self._pools(chain) if x.id is not None}
        out: dict[int, dict[str, Any]] = {
            tid: {"slug": x.slug, "name": x.operator or x.label or x.display_host,
                  "hashrate": {a: [None] * n for a in ALGOS}, "miners": {a: [None] * n for a in ALGOS}, "blocks": {a: [0] * n for a in ALGOS}}
            for tid, x in targets.items()
        }
        for r in conn.execute(
            """
            SELECT target_id, (bucket - ?) / ? AS i, algo, SUM(hashrate_sum) AS hs, SUM(hashrate_n) AS hn,
                   SUM(miners_sum) AS ms, SUM(miners_n) AS mn
              FROM pool_series WHERE bucket >= ? GROUP BY target_id, i, algo
            """,
            (t0, step, t0),
        ):
            p, i = out.get(int(r["target_id"])), int(r["i"])
            if p is None or not 0 <= i < n or r["algo"] not in ALGOS:
                continue
            if r["hn"]:
                p["hashrate"][r["algo"]][i] = float(f"{r['hs'] / r['hn']:.4g}")
            if r["mn"]:
                p["miners"][r["algo"]][i] = round(r["ms"] / r["mn"], 1)
        # the pool's own past, where the collector has nothing
        for r in conn.execute(
            """
            SELECT target_id, (bucket - ?) / ? AS i, algo, AVG(hashrate) AS h, AVG(miners) AS m
              FROM pool_series_ext WHERE bucket >= ? GROUP BY target_id, i, algo
            """,
            (t0, step, t0),
        ):
            p, i, a = out.get(int(r["target_id"])), int(r["i"]), r["algo"]
            if p is None or not 0 <= i < n or a not in ALGOS:
                continue
            if p["hashrate"][a][i] is None and r["h"] is not None:
                p["hashrate"][a][i] = float(f"{r['h']:.4g}")
            if p["miners"][a][i] is None and r["m"] is not None:
                p["miners"][a][i] = round(r["m"], 1)
        net = {a: [0] * n for a in ALGOS}
        for r in conn.execute(
            "SELECT (mined_at - ?) / ? AS i, algo, pool_id, COUNT(*) AS c FROM mined_blocks WHERE chain = ? AND mined_at >= ? GROUP BY i, algo, pool_id",
            (t0, step, chain.value, t0),
        ):
            i, a = int(r["i"]), r["algo"]
            if not 0 <= i < n or a not in ALGOS:
                continue
            net[a][i] += int(r["c"])
            if r["pool_id"] is not None and int(r["pool_id"]) in out:
                out[int(r["pool_id"])]["blocks"][a][i] += int(r["c"])
        first = conn.execute("SELECT MIN(bucket) AS b FROM pool_series").fetchone()   # own readings only
        pools = sorted(out.values(), key=lambda p: order.index(p["slug"]) if p["slug"] in order else 99)
        return {"range": rng, "step_s": step, "since": first["b"] if first and first["b"] else None, "t": t, "network": {"blocks": net}, "pools": pools}


def dumps(data: dict[str, Any]) -> bytes:
    return json.dumps(data, separators=(",", ":")).encode()
