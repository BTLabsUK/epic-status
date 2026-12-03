"""`epic-status rates …`: the collector's commands."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..config import settings as get_settings
from ..signed_public import Rejected, load_keyring
from . import backfill as backfill_mod
from . import collect as collect_mod
from . import meta as meta_mod
from . import sign, store
from .config import RatesConfig
from .config import load as load_config
from .http import FetchError, Fetcher, build_client

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Rates: collect prices, publish the files under /api/v1/rates/ (signed when a key is set).")


def _key(path: Path | None) -> Ed25519PrivateKey | None:
    """The signing key, or None: the files are then written as plain JSON.

    A key named explicitly (`--key`, `EPIC_STATUS_RATES_KEY`) must load, never silently
    skipped. With none named, the systemd credential is used if it exists. No key at all is
    an error when the instance requires signing (`EPIC_STATUS_RATES_REQUIRE_SIGNING`)."""
    settings = get_settings()
    p = path or settings.rates_key
    if p is None:
        default = sign.default_key_path()
        p = default if default is not None and default.exists() else None
    if p is None:
        if settings.rates_require_signing:
            typer.echo("no signing key and signing is required: pass --key, set EPIC_STATUS_RATES_KEY, "
                       "or run under systemd with LoadCredential=signing.key", err=True)
            raise typer.Exit(2)
        logging.getLogger(__name__).warning("no signing key: publishing unsigned files")
        return None
    try:
        return sign.load_key(p)
    except sign.SigningKeyError as exc:
        typer.echo(f"signing key: {exc}", err=True)
        raise typer.Exit(2) from None


def _with_site_agent(cfg: RatesConfig) -> RatesConfig:
    """The site file's user agent, when it has one, replaces the one in rates.toml."""
    agent = get_settings().site.rates.user_agent
    if not agent:
        return cfg
    return cfg.model_copy(update={"http": cfg.http.model_copy(update={"user_agent": agent})})


@app.command()
def collect(
    out: Annotated[Path | None, typer.Option(help="Output dir (default EPIC_STATUS_RATES_DIR).")] = None,
    db: Annotated[Path | None, typer.Option(help="Store (default EPIC_STATUS_RATES_DB).")] = None,
    price: Annotated[Path | None, typer.Option(help="Legacy price.json path (default "
                                                    "EPIC_STATUS_RATES_PRICE_FILE; unset: not written).")] = None,
    key: Annotated[Path | None, typer.Option(help="Signing key file (PEM PKCS8 Ed25519).")] = None,
    config: Annotated[Path | None, typer.Option(help="rates.toml.")] = None,
) -> None:
    """One run: fetch what is due, aggregate, store, write the files."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    s = get_settings()
    cfg = _with_site_agent(load_config(config or s.rates_config))
    signing_key = _key(key)
    paths = collect_mod.Paths(db=db or s.rates_db, out=out or s.rates_dir, price=price or s.rates_price_file,
                              source_id=s.site.rates.source_id)
    meta = meta_mod.load_extract()

    async def go() -> collect_mod.RunResult:
        async with build_client(cfg.http) as client:
            conn = store.connect(paths.db)
            try:
                return await collect_mod.run(conn, cfg, Fetcher(client, cfg.http), paths, signing_key, meta)
            finally:
                conn.close()

    try:
        with collect_mod.run_lock(paths.db):
            r = asyncio.run(go())
    except collect_mod.Busy as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(0) from None
    p = r.published
    cg = f" coingecko={r.coingecko:.6g}" if r.coingecko else ""
    usd = f"{p.usd:.6g}" if p.usd is not None else "-"
    typer.echo(f"epic/usd={usd} status={p.status} markets={p.markets}{cg} fx_date={r.fx_date} "
               f"rates={len(r.rates)} files=" + ",".join(f"{k}:{v}" for k, v in r.files.items()))


@app.command()
def backfill(
    db: Annotated[Path | None, typer.Option(help="Store (default EPIC_STATUS_RATES_DB).")] = None,
    since: Annotated[str, typer.Option(help="First day, YYYY-MM-DD.")] = "2023-01-01",
    epic: Annotated[bool, typer.Option(help="EPIC daily from NonKYC candles.")] = True,
    ecb: Annotated[bool, typer.Option(help="FX from the ECB history zip.")] = True,
    frankfurter: Annotated[bool, typer.Option(help="FX from the Frankfurter time series.")] = True,
    config: Annotated[Path | None, typer.Option(help="rates.toml.")] = None,
) -> None:
    """Seed the history once (safe to repeat: never overwrites live data)."""
    s = get_settings()
    cfg = _with_site_agent(load_config(config or s.rates_config))
    first = date.fromisoformat(since)
    today = datetime.now(UTC).date()

    async def go() -> None:
        async with build_client(cfg.http) as client:
            f = Fetcher(client, cfg.http)
            conn = store.connect(db or s.rates_db)
            try:
                if epic:
                    typer.echo(f"epic daily: {await backfill_mod.epic_daily(conn, cfg, f, first, today)} days")
                if frankfurter:
                    typer.echo(f"frankfurter: {await backfill_mod.fx_frankfurter(conn, cfg, f, first, today)} rows")
                if ecb:
                    typer.echo(f"ecb: {await backfill_mod.fx_ecb(conn, cfg, f, first)} rows")
            finally:
                conn.close()

    try:
        asyncio.run(go())
    except FetchError as exc:
        typer.echo(f"fetch failed: {exc.reason}", err=True)
        raise typer.Exit(1) from None


@app.command("build-meta")
def build_meta(
    src: Annotated[Path, typer.Argument(help="Dir with list-one.xml, currencyData.json, cur-<lang>.json.")],
    out: Annotated[Path, typer.Option(help="Extract to write.")] = meta_mod.EXTRACT,
) -> None:
    """Rebuild the committed currency extract from SIX ISO 4217 list one and CLDR JSON."""
    missing = [p for p in meta_mod.input_files(src).values() if not p.exists()]
    if missing:
        urls = meta_mod.input_urls()
        typer.echo("missing inputs: " + ", ".join(p.name for p in missing), err=True)
        typer.echo("download them from:\n  " + "\n  ".join(f"{k}: {v}" for k, v in urls.items()), err=True)
        raise typer.Exit(2)
    data = meta_mod.build_from_dir(src)
    meta_mod.write_extract(data, out)
    typer.echo(f"{out}: {len(data['currencies'])} currencies (ISO 4217 {data['iso4217']}, CLDR {data['cldr']})")


@app.command()
def keygen(
    out: Annotated[Path, typer.Option(help="Directory for <label>.key and <label>.pub.json.")],
    label: Annotated[str, typer.Option(help="Key label.")] = "rates-test",
    rank: Annotated[int, typer.Option(help="Rank in the keyring (1 online, 2 revoke).")] = 1,
) -> None:
    """Make an Ed25519 signing key (private part mode 0600) and its keyring entry."""
    try:
        priv, pub, kid = sign.keygen(out, label, rank)
    except FileExistsError:
        typer.echo(f"{out / (label + '.key')} exists; not overwritten", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"keyid {kid}\nprivate {priv}\npublic {pub}")


@app.command()
def verify(
    directory: Annotated[Path, typer.Argument(help="An output dir (latest.json, currencies.json, history/, daily/).")],
    keyring: Annotated[Path | None, typer.Option(help="Keyring JSON (default: [rates].keyring of the "
                                                      "site file).")] = None,
) -> None:
    """Check every signed file as the app does (FORMAT.md §5)."""
    ring_path = keyring or get_settings().site.rates.keyring
    if ring_path is None:
        typer.echo("no keyring: pass --keyring or set [rates].keyring in the site file", err=True)
        raise typer.Exit(2)
    ring = load_keyring(ring_path)
    now = datetime.now(UTC)
    files = [(directory / "latest.json", sign.RATES_TYPE), (directory / "currencies.json", sign.CURRENCIES_TYPE)]
    files += [(p, sign.HISTORY_TYPE) for p in sorted((directory / "history").glob("*.json"))]
    files += [(p, sign.HISTORY_TYPE) for p in sorted((directory / "daily").glob("*.json"))]
    bad = 0
    for path, ptype in files:
        if not path.exists():
            typer.echo(f"MISSING {path.name}")
            bad += 1
            continue
        try:
            payload, state = sign.verify_bytes(path.read_bytes(), ptype, ring, now)
        except Rejected as exc:
            typer.echo(f"REJECTED {path.relative_to(directory)}: {exc}")
            bad += 1
            continue
        left = datetime.strptime(payload["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC) - now
        if ptype != sign.HISTORY_TYPE or path.name == "usd.json":
            typer.echo(f"ok {path.relative_to(directory)} keyid={state['keyid']} serial={state['serial']} "
                       f"expires_in={left // timedelta(hours=1)}h bytes={path.stat().st_size}")
    hist = len(files) - 2
    typer.echo(f"{len(files) - bad}/{len(files)} files verified ({hist} history)")
    health = directory / "health.json"
    if health.exists():
        h = json.loads(health.read_text("utf-8"))
        typer.echo(f"health.json as_of={h.get('as_of')} epic={h.get('epic', {}).get('usd')} "
                   f"status={h.get('epic', {}).get('status')}")
    if bad:
        raise typer.Exit(1)


@app.command()
def migrate(
    to: Annotated[int | None, typer.Option(help="Schema version (default: newest).")] = None,
    db: Annotated[Path | None, typer.Option(help="Store (default EPIC_STATUS_RATES_DB).")] = None,
) -> None:
    """Bring the store's schema to a version, up or down."""
    import sqlite3

    conn = sqlite3.connect(db or get_settings().rates_db, isolation_level=None)
    try:
        typer.echo(f"schema version {store.migrate(conn, to)}")
    finally:
        conn.close()
