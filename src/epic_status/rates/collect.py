"""One collector run: fetch what is due, aggregate, store, publish.

The collector is a oneshot started every minute by `epic-rates.timer`. Everything that
must last from one run to the next (each source's health and backoff, the last FX
tables, the EPIC window, serials) is in the SQLite store's `kv` table.

What is fetched when:
  NonKYC markets and the majors (Coinbase, Kraken, Bitstamp)  every run
  Frankfurter                                                 every 15 min
  ECB daily XML, NBP table A                                  when a newer table is due (after
                                                              its publishing time on a weekday),
                                                              then every 30 min until it comes
  NBP table B                                                 the same, weekly (Wednesdays)
  CoinGecko                                                   every 10 min, as a check only
A 429 puts a source on hold for max(Retry-After, 300 s doubling per repeat), capped at 1 h.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, TypeVar

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import aggregate, fx, publish, sources, store
from .config import CRYPTO, RatesConfig
from .http import FetchError, Fetcher
from .sign import CURRENCIES_TYPE, HISTORY_TYPE, RATES_TYPE, fmt_ts

log = logging.getLogger("epic_status.rates")

T = TypeVar("T")

#: Which board group each source belongs to.
SOURCE_KINDS = {
    "nonkyc": "exchange", "coinbase": "crypto", "kraken": "crypto", "bitstamp": "crypto",
    "coingecko": "crypto", "frankfurter": "fx", "ecb": "fx", "nbp": "fx",
}
#: A central-bank table older than this is not used in the merge (NBP B is weekly).
CB_MAX_AGE_DAYS = 10
#: A currency whose last rate is older than this is no longer served.
FX_SERVE_MAX_AGE_DAYS = 30
#: Slack on "every N seconds" so a 60 s timer that fires a little early still counts.
DUE_SLACK_S = 30
PRUNE_EVERY_S = 3600


@dataclass(frozen=True)
class Paths:
    db: Path
    out: Path            # the rates directory (served as /api/v1/rates/)
    price: Path | None   # legacy price.json; None: not written
    source_id: str = "epic-status"   # the `source` field of that price.json


@dataclass
class RunResult:
    now: datetime
    published: aggregate.Published
    combined: aggregate.Combined
    rates: dict[str, float]
    fx_date: date | None
    fx_age_days: dict[str, int]
    coingecko: float | None
    files: dict[str, int] = field(default_factory=dict)   # name -> bytes written this run
    health: dict[str, Any] = field(default_factory=dict)


class Busy(RuntimeError):
    """Another run holds the lock."""


@contextmanager
def run_lock(db: Path) -> Iterator[None]:
    db.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(f"{db}.lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another collector run is in progress") from None
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------- schedule

def expected_day(now: datetime, publish_utc: str, weekday: int | None = None) -> date:
    """The newest table date that should exist at `now`: tables come on weekdays (or on
    one `weekday`, 0 = Monday) after `publish_utc`."""
    hh, mm = (int(x) for x in publish_utc.split(":"))
    day = now.date()
    if now.time() < time(hh, mm):
        day -= timedelta(days=1)
    while day.weekday() >= 5 or (weekday is not None and day.weekday() != weekday):
        day -= timedelta(days=1)
    return day


class Health:
    """Per-source health kept in kv `sources`: last_ok, last_error, last_error_at,
    fail_since (the first error since the last answer), last_attempt, backoff_until,
    backoffs, detail."""

    def __init__(self, data: dict[str, dict[str, Any]] | None, now: float, cfg: RatesConfig):
        self.data = {k: dict(v) for k, v in (data or {}).items()}
        self.now = now
        self.cfg = cfg

    def get(self, sid: str) -> dict[str, Any]:
        return self.data.setdefault(sid, {})

    def held(self, sid: str) -> bool:
        return float(self.get(sid).get("backoff_until") or 0) > self.now

    def due_every(self, sid: str, every_s: float) -> bool:
        last = self.get(sid).get("last_attempt")
        return last is None or self.now - float(last) >= every_s - DUE_SLACK_S

    def due_table(self, sid: str, have: date | None, expected: date, retry_s: float) -> bool:
        if have is not None and have >= expected:
            return False
        last = self.get(sid).get("last_attempt")
        return last is None or have is None or self.now - float(last) >= retry_s - DUE_SLACK_S

    def attempt(self, sid: str) -> None:
        self.get(sid)["last_attempt"] = self.now

    def ok(self, sid: str, detail: str | None = None) -> None:
        s = self.get(sid)
        s.update(last_ok=self.now, detail=detail, backoffs=0)
        s.pop("backoff_until", None)
        s.pop("fail_since", None)

    def fail(self, sid: str, reason: str, retry_after: float | None = None, is_429: bool = False) -> None:
        s = self.get(sid)
        s.update(last_error=reason, last_error_at=self.now, detail=None)
        s.setdefault("fail_since", self.now)
        if is_429:
            n = int(s.get("backoffs") or 0)
            hold = min(max(retry_after or 0.0, self.cfg.http.backoff_429_s * 2**n), self.cfg.http.backoff_429_max_s)
            s["backoff_until"] = self.now + hold
            s["backoffs"] = n + 1

    def is_ok(self, sid: str) -> bool:
        s = self.get(sid)
        return s.get("last_ok") is not None and float(s["last_ok"]) >= float(s.get("last_error_at") or 0)

    def report(self) -> list[dict[str, Any]]:
        out = []
        for sid, kind in SOURCE_KINDS.items():
            s = self.get(sid)
            last_ok = s.get("last_ok")
            ok = self.is_ok(sid)
            since = s.get("fail_since") or s.get("last_error_at")
            out.append({
                "id": sid, "kind": kind, "ok": ok,
                "last_ok": fmt_ts(datetime.fromtimestamp(last_ok, UTC)) if last_ok else None,
                "last_error": s.get("last_error"),
                "last_error_at": fmt_ts(datetime.fromtimestamp(s["last_error_at"], UTC)) if s.get("last_error_at") else None,
                "age_s": round(self.now - float(last_ok)) if last_ok else None,
                "failing_s": None if ok or since is None else round(self.now - float(since)),
                "detail": s.get("detail"),
                "backoff_until": fmt_ts(datetime.fromtimestamp(s["backoff_until"], UTC))
                if self.held(sid) else None,
            })
        return out


# ---------------------------------------------------------------------------- fetch

@dataclass
class Got:
    value: Any = None
    error: str | None = None
    retry_after: float | None = None
    is_429: bool = False


async def fetch_parse(fetcher: Fetcher, url: str, parse: Callable[[bytes], T],
                      params: dict[str, str] | None = None) -> Got:
    try:
        data = await fetcher.get(url, params=params)
        return Got(parse(data))
    except FetchError as exc:
        return Got(error=exc.reason, retry_after=exc.retry_after, is_429=exc.reason == "HTTP 429")
    except sources.ParseError as exc:
        return Got(error=f"parse: {exc}")


def record(health: Health, sid: str, results: dict[str, Got]) -> None:
    """One source's health from its requests this run: ok if any answered, with the
    failures named in `detail`."""
    failed = {k: g for k, g in results.items() if g.error}
    if len(failed) < len(results):
        health.ok(sid, ", ".join(f"{k}: {g.error}" for k, g in failed.items()) or None)
        return
    first = next(iter(failed.values()), None)
    if first is not None:
        throttled = next((g for g in failed.values() if g.is_429), None)
        health.fail(sid, first.error or "error", throttled.retry_after if throttled else None, throttled is not None)


def _quotes_json(q: dict[str, sources.Quote]) -> dict[str, list[Any]]:
    return {k: [v.rate, v.day.isoformat()] for k, v in q.items()}


def _quotes(d: dict[str, Any] | None) -> dict[str, sources.Quote]:
    return {k: sources.Quote(float(v[0]), date.fromisoformat(v[1])) for k, v in (d or {}).items()}


def _newest(q: dict[str, sources.Quote]) -> date | None:
    return max((v.day for v in q.values()), default=None)


# ---------------------------------------------------------------------------- run

def _nonkyc(data: bytes, symbol: str) -> sources.Ticker:
    return sources.nonkyc_market(data, symbol)


async def run(conn: sqlite3.Connection, cfg: RatesConfig, fetcher: Fetcher, paths: Paths,
              key: Ed25519PrivateKey | None, meta: list[dict[str, Any]], now: datetime | None = None) -> RunResult:
    now = (now or datetime.now(UTC)).replace(microsecond=0)
    now_s = int(now.timestamp())
    health = Health(store.get(conn, "sources"), now_s, cfg)
    src = cfg.sources
    jobs: dict[tuple[str, str], Any] = {}

    def job(sid: str, name: str, url: str, parse: Callable[[bytes], Any], params: dict[str, str] | None = None) -> None:
        jobs[(sid, name)] = fetch_parse(fetcher, url, parse, params)

    # Exchanges and majors: every run.
    if not health.held("nonkyc"):
        for m in (*cfg.epic.markets, *cfg.epic.legs):
            job("nonkyc", m.id, src.nonkyc.market_url.format(symbol=m.symbol),
                partial(_nonkyc, symbol=m.symbol))
    if not health.held("coinbase"):
        for asset, product in src.coinbase.products.items():
            job("coinbase", asset, src.coinbase.url.format(product=product), sources.coinbase_ticker)
    if not health.held("kraken"):
        job("kraken", "all", src.kraken.url, lambda b: sources.kraken_tickers(b, src.kraken.pairs),
            {"pair": src.kraken.query})
    if not health.held("bitstamp"):
        job("bitstamp", "all", src.bitstamp.url, lambda b: sources.bitstamp_tickers(b, src.bitstamp.pairs))

    # FX: when due.
    ff_cache = store.get(conn, "cache:frankfurter") or {}
    ecb_cache = store.get(conn, "cache:ecb") or {}
    nbp_a_cache = store.get(conn, "cache:nbp_a") or {}
    nbp_b_cache = store.get(conn, "cache:nbp_b") or {}
    if not health.held("frankfurter") and health.due_every("frankfurter", src.frankfurter.every_s):
        job("frankfurter", "rates", src.frankfurter.url, sources.frankfurter_rates, {"base": "USD"})
    if not health.held("ecb") and health.due_table(
            "ecb", _newest(_quotes(ecb_cache.get("rates"))), expected_day(now, src.ecb.publish_utc), src.ecb.retry_s):
        job("ecb", "daily", src.ecb.url, sources.ecb_daily)
    if not health.held("nbp"):
        nbp_due_a = health.due_table("nbp", _newest(_quotes(nbp_a_cache.get("rates"))),
                                     expected_day(now, src.nbp.publish_utc), src.nbp.retry_s)
        nbp_due_b = health.due_table("nbp", _newest(_quotes(nbp_b_cache.get("rates"))),
                                     expected_day(now, src.nbp.publish_utc, weekday=2), src.nbp.retry_s)
        if nbp_due_a or nbp_due_b:
            job("nbp", "A", src.nbp.url.format(table="A"), sources.nbp_table)
            job("nbp", "B", src.nbp.url.format(table="B"), sources.nbp_table)
    if not health.held("coingecko") and health.due_every("coingecko", src.coingecko.every_s):
        job("coingecko", "epic", src.coingecko.url, sources.coingecko_epic)

    keys = list(jobs)
    results = dict(zip(keys, await asyncio.gather(*jobs.values()), strict=True))
    by_source: dict[str, dict[str, Got]] = {}
    for (sid, name), got in results.items():
        by_source.setdefault(sid, {})[name] = got
    for sid, res in by_source.items():
        health.attempt(sid)
        record(health, sid, res)

    # Majors.
    venues: dict[str, dict[str, float]] = {}
    cb = {a: g.value for a, g in by_source.get("coinbase", {}).items() if g.value is not None}
    if cb:
        venues["coinbase"] = cb
    for venue in ("kraken", "bitstamp"):
        g = by_source.get(venue, {}).get("all")
        if g is not None and g.value:
            venues[venue] = g.value
    majors = aggregate.majors_median(venues)
    majors_usd = {a: p for a, (p, _) in majors.items()}

    # EPIC.
    nk = by_source.get("nonkyc", {})
    legs = {m.id: nk[m.id].value for m in cfg.epic.legs if m.id in nk and nk[m.id].value is not None}
    verdicts = [
        aggregate.evaluate(m, nk[m.id].value if m.id in nk else None, legs, majors_usd, now, cfg.epic.rules,
                           (nk[m.id].error if m.id in nk else "on_hold"))
        for m in cfg.epic.markets
    ]
    combined = aggregate.combine(verdicts, cfg.epic.rules)
    state = aggregate.EpicState.from_json(store.get(conn, "epic_state"))
    pub, state = aggregate.step(state, combined, now_s, cfg.epic.rules)

    # FX tables: cache what came, then merge.
    def cache(sid: str, name: str, key: str) -> dict[str, Any]:
        g = by_source.get(sid, {}).get(name)
        if g is not None and g.value is not None:
            c = {"rates": _quotes_json(g.value), "at": now_s}
            store.put(conn, key, c)
            return c
        return {}

    ff_cache = cache("frankfurter", "rates", "cache:frankfurter") or ff_cache
    ecb_cache = cache("ecb", "daily", "cache:ecb") or ecb_cache
    nbp_a_cache = cache("nbp", "A", "cache:nbp_a") or nbp_a_cache
    nbp_b_cache = cache("nbp", "B", "cache:nbp_b") or nbp_b_cache
    today = now.date()

    def recent(q: dict[str, sources.Quote], days: int) -> dict[str, sources.Quote] | None:
        newest = _newest(q)
        return q if newest is not None and (today - newest).days <= days else None

    ff = _quotes(ff_cache.get("rates"))
    ff_fresh = (recent(ff, src.frankfurter.max_date_age_days)
                if ff and now_s - int(ff_cache.get("at", 0)) <= src.frankfurter.fresh_s else None)
    ecb = recent(_quotes(ecb_cache.get("rates")), CB_MAX_AGE_DAYS)
    nbp_a = recent(_quotes(nbp_a_cache.get("rates")), CB_MAX_AGE_DAYS)
    nbp_b = recent(_quotes(nbp_b_cache.get("rates")), CB_MAX_AGE_DAYS)
    nbp: dict[str, sources.Quote] | None = None
    if nbp_a:
        try:
            nbp = sources.nbp_per_usd(nbp_a, nbp_b)
        except sources.ParseError:
            nbp = None
    fiat_codes = [m["code"].upper() for m in meta if m["kind"] in ("fiat", "metal")]
    merged = fx.merge(fiat_codes, ff_fresh, ecb, nbp, fx.from_json(store.get(conn, "fx_rates")),
                      fx.from_json(store.get(conn, "fx_pending")), cfg.fx, today)
    served_fx = {c: r for c, r in merged.rates.items() if (today - r.day).days <= FX_SERVE_MAX_AGE_DAYS}

    # CoinGecko: a check, never a price.
    cg_got = by_source.get("coingecko", {}).get("epic")
    if cg_got is not None and cg_got.value is not None:
        store.put(conn, "coingecko", {"usd": cg_got.value, "at": now_s})
    cg = store.get(conn, "coingecko")

    # Store.
    good = pub.as_of == now_s and pub.usd is not None
    obs: list[tuple[str, str, float | None, bool, str | None, str | None]] = []
    for v in combined.verdicts:
        detail = ",".join(f"{k}={x:.4g}" for k, x in (("spread", v.spread), ("age_s", v.age_s),
                                                      ("vol", v.volume_usd)) if x is not None)
        obs.append(("nonkyc", v.id, v.usd, v.used, v.reason or v.note, detail or None))
    for leg_id, t in legs.items():
        obs.append(("nonkyc", leg_id, t.last, True, None, None))
    for venue, prices in venues.items():
        obs.extend((venue, a, p, True, None, None) for a, p in prices.items())
    for (sid, name), got in results.items():
        if got.error:
            obs.append((sid, name, None, False, got.error[:200], None))
    store.add_observations(conn, now_s, obs)
    store.add_run(conn, now_s, combined.usd, pub.usd, pub.status, pub.markets, pub.volume_usd, combined.spread)
    store.add_majors(conn, now_s, majors)
    if good and pub.usd is not None:
        store.set_point(conn, "epic", now_s, pub.usd)
    for asset, price in majors_usd.items():
        store.set_point(conn, asset.lower(), now_s, price)
    store.set_fx(conn, [(r.day, c, r.rate, r.source) for c, r in merged.rates.items() if r.source != "last"])
    store.put(conn, "epic_state", state.to_json())
    store.put(conn, "fx_rates", fx.to_json(merged.rates))
    store.put(conn, "fx_pending", fx.to_json(merged.pending))
    store.put(conn, "sources", health.data)
    if now_s - int(store.get(conn, "pruned_at") or 0) >= PRUNE_EVERY_S:
        store.prune(conn, now_s)
        store.put(conn, "pruned_at", now_s)

    # Publish.
    meta_codes = {m["code"] for m in meta}
    crypto_usd = {a: p for a, p in majors_usd.items() if a in CRYPTO}
    if not crypto_usd:   # majors down this run: last stored coin prices (<= 1 h old)
        for a in CRYPTO:
            last = store.series(conn, store.RES_5M, a.lower(), now_s - 3600)
            if last:
                crypto_usd[a] = last[max(last)]
    rates = (publish.rates_map(pub.usd, {c: r.rate for c, r in served_fx.items()}, crypto_usd, meta_codes)
             if pub.usd is not None else {})
    fx_date = fx.fx_date({c: r for c, r in served_fx.items() if r.source != "peg"}) or fx.fx_date(served_fx)
    fx_age = {c.lower(): (today - r.day).days for c, r in served_fx.items()
              if (today - r.day).days > cfg.fx.age_note_days and c.lower() in rates}
    result = RunResult(now, pub, combined, rates, fx_date, fx_age, float(cg["usd"]) if cg else None)
    publish_all(conn, cfg, paths, key, meta, result, majors, merged, health, cg)
    return result


def change_24h(conn: sqlite3.Connection, now_s: int, usd: float) -> float | None:
    old = store.run_near(conn, now_s - 86400, 1800)
    if old is None:
        hourly = store.series(conn, store.RES_1H, "epic", now_s - 86400 - 3600)
        before = [v for t, v in hourly.items() if t <= now_s - 86400 + 3600]
        old = before[-1] if before else None
    return round(usd / old - 1, 4) if old else None


def publish_all(conn: sqlite3.Connection, cfg: RatesConfig, paths: Paths, key: Ed25519PrivateKey | None,
                meta: list[dict[str, Any]], r: RunResult, majors: dict[str, tuple[float, int]],
                merged: fx.FxResult, health: Health, cg: dict[str, Any] | None) -> None:
    now, pub = r.now, r.published
    now_s = int(now.timestamp())
    out = paths.out
    files = store.get(conn, "files") or {}
    epic: dict[str, Any] | None = None
    if pub.usd is not None and pub.as_of is not None:
        as_of = datetime.fromtimestamp(pub.as_of, UTC)
        epic = {"usd": publish.sig(pub.usd), "as_of": fmt_ts(as_of),
                "change_24h": change_24h(conn, now_s, pub.usd),
                "volume_usd_24h": round(pub.volume_usd, 2), "markets": pub.markets, "status": pub.status}
        serial = publish.next_serial(conn, "latest", now)
        r.files["latest.json"] = publish.sign_to(out / "latest.json", publish.latest_payload(
            serial=serial, now=now, days=cfg.publish.latest_days, epic=epic, fx_date=r.fx_date,
            rates=r.rates, fx_age_days=r.fx_age_days), RATES_TYPE, key)
        files.update(latest_serial=serial, latest_at=now_s)
        if paths.price is not None:
            body = publish.legacy_price(now=now, epic_as_of=as_of, rates=r.rates, codes=cfg.publish.legacy_codes,
                                        source=paths.source_id)
            publish.write_atomic(paths.price, body)
            r.files["price.json"] = len(body)

    served = set(r.rates)
    currencies = publish.currencies_list(meta, served)
    digest = publish.currencies_digest(currencies)
    cur_path = out / "currencies.json"
    if currencies and (digest != files.get("currencies_digest") or not cur_path.exists()
                       or now_s - int(files.get("currencies_at", 0)) >= cfg.publish.currencies_refresh_days * 86400):
        serial = publish.next_serial(conn, "currencies", now)
        r.files["currencies.json"] = publish.sign_to(cur_path, publish.currencies_payload(
            serial=serial, now=now, days=cfg.publish.currencies_days, currencies=currencies), CURRENCIES_TYPE, key)
        files.update(currencies_digest=digest, currencies_at=now_s, currencies_serial=serial)

    bucket = now_s - now_s % store.RES_5M
    hist_dir = out / "history"
    missing = [c for c in served if not (hist_dir / f"{c}.json").exists()]
    if served and (files.get("history_bucket") != bucket or missing):
        kinds = {m["code"]: m["kind"] for m in meta}
        codes = sorted(served) if files.get("history_bucket") != bucket else sorted(missing)
        cache: dict[tuple[int, int], dict[int, float]] = {}
        serial = publish.next_serial(conn, "history", now)
        total = 0
        for code in codes:
            series = publish.history_series(conn, code, kinds.get(code, "fiat"), now, cache)
            total += publish.sign_to(hist_dir / f"{code}.json", publish.history_payload(
                serial=serial, now=now, days=cfg.publish.history_days, code=code, series=series), HISTORY_TYPE, key)
        r.files["history/*"] = total
        files.update(history_bucket=bucket, history_at=now_s, history_serial=serial)

    # daily/: the same payload type, one point a day. Today's point moves through the day,
    # so the files are rewritten hourly (and when one is missing).
    hour = now_s - now_s % store.RES_1H
    daily_dir = out / "daily"
    missing = [c for c in served if not (daily_dir / f"{c}.json").exists()]
    if served and (files.get("daily_bucket") != hour or missing):
        kinds = {m["code"]: m["kind"] for m in meta}
        codes = sorted(served) if files.get("daily_bucket") != hour else sorted(missing)
        dcache: dict[tuple[int, int], dict[int, float]] = {}
        serial = publish.next_serial(conn, "daily", now)
        total = 0
        for code in codes:
            series = publish.history_series(conn, code, kinds.get(code, "fiat"), now, dcache, publish.DAILY)
            total += publish.sign_to(daily_dir / f"{code}.json", publish.history_payload(
                serial=serial, now=now, days=cfg.publish.history_days, code=code, series=series), HISTORY_TYPE, key)
        r.files["daily/*"] = total
        files.update(daily_bucket=hour, daily_serial=serial)
    store.put(conn, "files", files)

    fx_sources: dict[str, int] = {}
    for rate in merged.rates.values():
        fx_sources[rate.source] = fx_sources.get(rate.source, 0) + 1
    gap = None
    if cg and pub.usd:
        gap = {"usd": cg["usd"], "gap": round(pub.usd / float(cg["usd"]) - 1, 4),
               "as_of": fmt_ts(datetime.fromtimestamp(cg["at"], UTC))}
    srcs = health.report()
    extract = {"id": "meta", "kind": "meta", "ok": bool(meta), "last_ok": None, "last_error": None,
               "age_s": None, "detail": f"{len(meta)} currencies in the extract"}
    report = {
        "as_of": fmt_ts(now),
        "epic": {**(epic or {"usd": None, "status": pub.status}), "spread": r.combined.spread,
                 "raw": r.combined.usd, "held": pub.held, "coingecko": gap,
                 "markets_detail": [
                     {"id": v.id, "usd": v.usd, "volume_usd": v.volume_usd, "reason": v.reason, "note": v.note,
                      "spread": v.spread, "age_s": None if v.age_s is None else round(v.age_s), "used": v.used,
                      "out_s": None if v.used else round(pub.out_s.get(v.id, 0.0))}
                     for v in r.combined.verdicts]},
        "majors": {a: {"usd": p, "venues": n} for a, (p, n) in sorted(majors.items())},
        "sources": [*srcs, extract],
        "fx": {"date": r.fx_date.isoformat() if r.fx_date else None,
               "currencies": sum(1 for c in r.rates if c not in {x.lower() for x in CRYPTO} and c != "usd") + 1,
               "sources": dict(sorted(fx_sources.items())), "old": r.fx_age_days,
               "notes": dict(sorted(merged.notes.items()))},
        "files": {"latest_serial": files.get("latest_serial"),
                  "latest_at": fmt_ts(datetime.fromtimestamp(files["latest_at"], UTC)) if files.get("latest_at") else None,
                  "currencies_serial": files.get("currencies_serial"), "history_serial": files.get("history_serial"),
                  "daily_serial": files.get("daily_serial"), "served": len(served)},
    }
    body = publish.json_bytes(report)
    publish.write_atomic(out / "health.json", body)
    r.files["health.json"] = len(body)
    r.health = report
