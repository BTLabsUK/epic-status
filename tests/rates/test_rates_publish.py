"""The published files: atomic writes, serials, payload shapes, history series."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from epic_status.rates import publish, store

from .conftest import NOW


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    return store.connect(tmp_path / "rates.db")


def test_write_atomic(tmp_path: Path) -> None:
    path = tmp_path / "out" / "latest.json"
    publish.write_atomic(path, b"one")
    publish.write_atomic(path, b"two")
    assert path.read_bytes() == b"two"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert sorted(p.name for p in path.parent.iterdir()) == ["latest.json"]


def test_write_atomic_failure_keeps_the_old_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "latest.json"
    publish.write_atomic(path, b"old")

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        publish.write_atomic(path, b"new")
    assert path.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["latest.json"]


def test_serial_strictly_increasing(conn: sqlite3.Connection) -> None:
    a = publish.next_serial(conn, "latest", NOW)
    b = publish.next_serial(conn, "latest", NOW)                        # same second
    c = publish.next_serial(conn, "latest", NOW - timedelta(hours=1))   # clock stepped back
    d = publish.next_serial(conn, "latest", NOW + timedelta(minutes=1))
    assert a == int(NOW.timestamp()) and a < b < c < d
    assert d == int(NOW.timestamp()) + 60
    assert publish.next_serial(conn, "history", NOW) == a              # per file


def test_serial_survives_reconnect(tmp_path: Path) -> None:
    c1 = store.connect(tmp_path / "r.db")
    first = publish.next_serial(c1, "latest", NOW)
    c1.close()
    c2 = store.connect(tmp_path / "r.db")
    assert publish.next_serial(c2, "latest", NOW) == first + 1


def test_rates_map() -> None:
    m = publish.rates_map(2.0, {"EUR": 0.9, "XAU": 0.0004, "KPW": 900.0}, {"BTC": 50_000.0, "XMR": 0.0},
                          {"usd", "eur", "xau", "btc", "xmr"})
    assert m == {"btc": 4e-05, "eur": 1.8, "usd": 2.0, "xau": 0.0008}
    assert list(m) == sorted(m)
    assert publish.sig(1.23456789) == 1.23457


def test_latest_payload_shape() -> None:
    p = publish.latest_payload(serial=5, now=NOW, days=2, epic={"usd": 1.0}, fx_date=date(2026, 12, 2),
                               rates={"usd": 1.0}, fx_age_days={})
    assert p["expires_at"] == "2026-12-05T09:20:00Z" and p["fx_date"] == "2026-12-02"
    assert "fx_age_days" not in p
    p = publish.latest_payload(serial=5, now=NOW, days=2, epic={}, fx_date=None, rates={}, fx_age_days={"ars": 5})
    assert p["fx_age_days"] == {"ars": 5} and p["fx_date"] is None


def test_legacy_price_shape() -> None:
    rates = {"usd": 0.98, "eur": 0.9, "btc": 1.7e-05, "xau": 0.0003}
    body = json.loads(publish.legacy_price(now=NOW, epic_as_of=NOW - timedelta(minutes=1), rates=rates,
                                           codes=("usd", "eur", "btc", "jpy"), source="example"))
    assert body == {
        "schema": 1, "coin": "epic-cash", "source": "example",
        "updated_at": "2026-12-03T09:20:00Z", "source_updated_at": "2026-12-03T09:19:00Z",
        "prices": {"usd": 0.98, "eur": 0.9, "btc": 1.7e-05},
    }


def test_currencies_digest_changes_with_the_list() -> None:
    meta = [{"code": "usd", "kind": "fiat"}, {"code": "eur", "kind": "fiat"}]
    a = publish.currencies_list(meta, {"usd"})
    b = publish.currencies_list(meta, {"usd", "eur"})
    assert a == [meta[0]]
    assert publish.currencies_digest(a) != publish.currencies_digest(b)


def ts(dt: datetime) -> int:
    return int(dt.timestamp())


def test_history_series_fiat_and_crypto(conn: sqlite3.Connection) -> None:
    # EPIC at 1.0 every 5 min for the last 2 hours, and daily for 10 days.
    for i in range(24):
        store.set_point(conn, "epic", ts(NOW) - i * 300, 1.0 + i * 0.01, (store.RES_5M, store.RES_1H))
    for d in range(10):
        store.set_point(conn, "epic", ts(NOW) - d * 86400, 1.0, (store.RES_1D,))
    store.set_point(conn, "btc", ts(NOW), 50_000.0)
    store.set_fx(conn, [(date(2026, 11, 30), "EUR", 0.9, "ecb"), (date(2026, 12, 2), "EUR", 0.8, "ecb")])
    usd = publish.history_series(conn, "usd", "fiat", NOW)
    assert [usd[k]["step"] for k in ("1d", "7d", "30d", "1y", "all")] == [300, 3600, 14400, 86400, 604800]
    assert len(usd["1d"]["v"]) == 288 and len(usd["7d"]["v"]) == 168 and len(usd["1y"]["v"]) == 365
    assert usd["1d"]["v"][-1] == 1.0 and usd["1d"]["v"][-2] == 1.01
    assert usd["1d"]["v"][0] is None
    assert usd["1d"]["start"] + 287 * 300 == ts(NOW) - ts(NOW) % 300
    eur = publish.history_series(conn, "eur", "fiat", NOW)
    assert eur["1d"]["v"][-1] == 0.8                     # the rate of 2 Dec carried forward
    days = eur["1y"]["v"]
    assert days[-1] == 0.8 and days[-3] == 0.9           # 1 Dec uses 30 Nov
    assert days[-10] == 0.9                              # 24 Nov: within a week before the first rate
    assert days[-11] is None
    btc = publish.history_series(conn, "btc", "crypto", NOW)
    assert btc["1d"]["v"][-1] == publish.sig(1.0 / 50_000)
    assert btc["1d"]["v"][-2] is None                    # no coin price in that bucket
    allv = usd["all"]["v"]
    assert allv[-1] == 1.0 and usd["all"]["start"] % 604800 == 0
    daily = publish.history_series(conn, "eur", "fiat", NOW, series=publish.DAILY)
    assert set(daily) == {"all"} and daily["all"]["step"] == 86400
    assert len(daily["all"]["v"]) == 10 and daily["all"]["v"] == days[-10:]   # from the first stored day


def test_history_payload(conn: sqlite3.Connection) -> None:
    p = publish.history_payload(serial=1, now=NOW, days=7, code="eur", series={})
    assert p["expires_at"] == (NOW + timedelta(days=7)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert p["code"] == "eur" and p["schema"] == 1


def test_sign_to_without_a_key_writes_the_bare_payload(tmp_path: Path) -> None:
    from epic_status.rates.publish import sign_to

    target = tmp_path / "latest.json"
    size = sign_to(target, {"serial": 1, "rates": {"usd": 1.0}}, "application/vnd.example+json", None)
    assert json.loads(target.read_bytes()) == {"serial": 1, "rates": {"usd": 1.0}}
    assert size == target.stat().st_size
