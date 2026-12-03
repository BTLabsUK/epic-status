"""The JSON answers under /api/v1/price/ and /api/v1/currencies, read from the files."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from epic_status.api import create_app
from epic_status.config import Settings
from epic_status.rates import query, sign
from epic_status.render import render_api

NOW = datetime(2026, 12, 3, 9, 20, 0, tzinfo=UTC)
T = int(NOW.timestamp())
DAY = 86400


def _series(step: int, n: int, value: float, end: int = T) -> dict[str, Any]:
    end -= end % step
    return {"step": step, "start": end - (n - 1) * step, "v": [value] * n}


def write(out: Path, key: Ed25519PrivateKey | None = None) -> None:
    def put(name: str, payload: dict[str, Any], ptype: str) -> None:
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(sign.envelope(payload, ptype, key) if key else json.dumps(payload).encode())

    put("latest.json", {"schema": 1, "as_of": "2026-12-03T09:20:00Z",
                        "epic": {"usd": 1.0, "as_of": "2026-12-03T09:20:00Z", "status": "ok"},
                        "rates": {"usd": 1.0, "eur": 0.8, "btc": 1.25e-05}}, sign.RATES_TYPE)
    put("currencies.json", {"schema": 1, "currencies": [
        {"code": "eur", "kind": "fiat", "digits": 2, "symbol": "€", "names": {"en": "Euro", "de": "Euro"}},
        {"code": "usd", "kind": "fiat", "digits": 2, "symbol": "$", "names": {"en": "US Dollar"}},
        {"code": "kpw", "kind": "fiat", "digits": 0, "symbol": "₩", "names": {"en": "North Korean Won"}},
    ]}, sign.CURRENCIES_TYPE)
    hist = {"1d": _series(300, 288, 0.8), "7d": _series(3600, 168, 0.79), "30d": _series(14400, 180, 0.78),
            "1y": _series(DAY, 365, 0.77), "all": _series(604800, 53, 0.76)}
    hist["1d"]["v"][-2] = None
    put("history/eur.json", {"schema": 1, "code": "eur", "as_of": "2026-12-03T09:20:00Z", "series": hist},
        sign.HISTORY_TYPE)
    daily = _series(DAY, 700, 0.75)
    daily["v"][0] = None
    put("daily/eur.json", {"schema": 1, "code": "eur", "as_of": "2026-12-03T09:20:00Z", "series": {"all": daily}},
        sign.HISTORY_TYPE)


@pytest.fixture
def files(tmp_path: Path) -> query.Files:
    write(tmp_path)
    return query.Files(tmp_path)


def test_price_both_ways(files: query.Files) -> None:
    p = query.price(files, "EPIC", "EUR")
    assert p == {"pair": "EPIC/EUR", "base": "EPIC", "quote": "EUR", "price": 0.8,
                 "as_of": "2026-12-03T09:20:00Z", "status": "ok"}
    inv = query.price(files, "eur", "epic", amount=10)
    assert inv["pair"] == "EUR/EPIC" and inv["base"] == "EUR" and inv["quote"] == "EPIC"
    assert inv["price"] == 1.25 and inv["value"] == 12.5
    assert query.price(files, "epic", "btc")["price"] == 1.25e-05
    assert query.price(files, "btc", "epic")["price"] == 80000.0


def test_price_errors(files: query.Files, tmp_path: Path) -> None:
    for base, quote, status in (("epic", "xyz", 404), ("eur", "usd", 400), ("epic", "epic", 400),
                                ("epic", "../latest", 404), ("epic", "kpw", 404)):
        with pytest.raises(query.QueryError) as e:
            query.price(files, base, quote)
        assert e.value.status == status, (base, quote)
    with pytest.raises(query.QueryError) as e:
        query.price(query.Files(tmp_path / "none"), "epic", "eur")
    assert e.value.status == 503


def test_at_takes_the_finest_series(files: query.Files) -> None:
    hour_ago = query.price(files, "epic", "eur", at=T - 3600)
    assert hour_ago["price"] == 0.8 and hour_ago["resolution"] == "5m"
    assert hour_ago["time"] == "2026-12-03T08:20:00Z" and hour_ago["at"] == "2026-12-03T08:20:00Z"
    gap = query.price(files, "epic", "eur", at=T - T % 300 - 300)     # a null 5-minute bucket: 1 hour
    assert gap["price"] == 0.79 and gap["resolution"] == "1h"
    assert query.price(files, "epic", "eur", at=T - 10 * DAY)["resolution"] == "4h"
    old = query.price(files, "epic", "eur", at=T - 500 * DAY, amount=100)
    assert old["price"] == 0.75 and old["resolution"] == "1d" and old["value"] == 75.0
    assert old["time"].endswith("T00:00:00Z")
    with pytest.raises(query.QueryError) as e:
        query.price(files, "epic", "eur", at=T - 699 * DAY)        # null first day: nothing coarser covers it
    assert e.value.status == 404
    with pytest.raises(query.QueryError) as e:
        query.price(files, "epic", "usd", at=T - 3600)              # no history file
    assert e.value.status == 404


def test_parse_at_and_amount() -> None:
    assert query.parse_at("2026-11-30", NOW) == int(datetime(2026, 11, 30, tzinfo=UTC).timestamp())
    assert query.parse_at("2026-11-30T14:05:00Z", NOW) == query.parse_at("2026-11-30T15:05:00+01:00", NOW)
    assert query.parse_at("2026-11-30T14:05:00", NOW) == query.parse_at("2026-11-30T14:05:00Z", NOW)
    assert query.parse_at(str(T - 5), NOW) == T - 5
    assert query.parse_at(None, NOW) is None
    for bad in ("yesterday", "2026-13-01", "2027-01-01", "x" * 500):
        with pytest.raises(query.QueryError) as e:
            query.parse_at(bad, NOW)
        assert e.value.status == 400, bad
    assert query.parse_amount("250") == 250.0 and query.parse_amount(None) is None
    for bad in ("nan", "inf", "-1", "1e16", "ten"):
        with pytest.raises(query.QueryError):
            query.parse_amount(bad)


def test_currencies_and_all_prices(files: query.Files) -> None:
    cur = query.currencies(files)
    assert cur["count"] == 2                                   # kpw has no rate: left out
    assert cur["currencies"][0] == {"code": "eur", "name": "Euro", "kind": "fiat", "symbol": "€", "digits": 2}
    allp = query.all_prices(files)
    assert allp["base"] == "EPIC" and allp["status"] == "ok"
    assert allp["prices"] == {"btc": 1.25e-05, "eur": 0.8, "usd": 1.0}


def test_history(files: query.Files) -> None:
    h = query.history(files, "epic", "eur", "7d")
    assert h["pair"] == "EPIC/EUR" and h["step"] == 3600 and len(h["points"]) == 168
    assert h["points"][-1] == {"time": "2026-12-03T09:00:00Z", "price": 0.79}
    day = query.history(files, "eur", "epic", "1d")
    assert day["points"][-2]["price"] is None and day["points"][-1]["price"] == 1.25
    with pytest.raises(query.QueryError) as e:
        query.history(files, "epic", "eur", "2y")
    assert e.value.status == 400


def test_signed_files_read_the_same(tmp_path: Path) -> None:
    write(tmp_path, Ed25519PrivateKey.generate())
    files = query.Files(tmp_path)
    assert query.price(files, "epic", "eur", at=T - 500 * DAY)["price"] == 0.75
    assert query.currencies(files)["count"] == 2


def test_the_api_page_names_signed_files(tmp_path: Path) -> None:
    write(tmp_path, Ed25519PrivateKey.generate())
    html = render_api(settings=Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml",
                                        rates_dir=tmp_path))
    assert "<h2>Signed files (for wallets)</h2>" in html and "base64-encoded" in html
    write(tmp_path / "plain")
    html = render_api(settings=Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml",
                                        rates_dir=tmp_path / "plain"))
    assert "<h2>Rates files</h2>" in html and "base64" not in html


def test_a_changed_file_is_read_again(files: query.Files, tmp_path: Path) -> None:
    assert query.price(files, "epic", "eur")["price"] == 0.8
    doc = json.loads((tmp_path / "latest.json").read_bytes())
    doc["rates"]["eur"] = 0.81234
    (tmp_path / "latest.json").write_text(json.dumps(doc))
    assert query.price(files, "epic", "eur")["price"] == 0.81234


async def test_routes(tmp_path: Path) -> None:
    out = tmp_path / "out"
    write(out)
    app = create_app(Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml", rates_dir=out))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        r = await c.get("/api/v1/price/epic/EUR?amount=250")
        assert r.status_code == 200 and r.json()["value"] == 200.0
        assert r.headers["cache-control"] == "public, max-age=60"
        assert r.headers["access-control-allow-origin"] == "*"
        r = await c.get("/api/v1/price/eur/epic", params={"at": "2026-12-03T08:20:00Z"})
        assert r.status_code == 200 and r.json()["resolution"] == "5m"
        assert (await c.get("/api/v1/price/epic")).json()["prices"]["eur"] == 0.8
        assert (await c.get("/api/v1/currencies")).json()["count"] == 2
        latest = await c.get("/api/v1/rates/latest")
        assert latest.status_code == 200 and latest.json() == json.loads((out / "latest.json").read_bytes())
        h = await c.get("/api/v1/price/epic/eur/history", params={"range": "1y"})
        assert h.status_code == 200 and h.json()["step"] == 86400
        assert (await c.get("/api/v1/price/epic/eur/history")).json()["range"] == "30d"
        assert (await c.head("/api/v1/price/epic/eur")).status_code == 200
        bad = await c.get("/api/v1/price/epic/zzz")
        assert bad.status_code == 404 and "error" in bad.json()
        assert (await c.get("/api/v1/price/epic/eur", params={"at": "soon"})).status_code == 400
        assert (await c.get("/api/v1/price/epic/eur/history", params={"range": "5y"})).status_code == 400
    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/v1/price/{base}/{quote}", "/api/v1/currencies", "/api/v1/rates/latest"} <= paths
