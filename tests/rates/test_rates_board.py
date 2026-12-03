"""The board's side of the rates: the problem thresholds, the monitor check at /market/ok,
the Rates page and the board's price line."""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import respx

from epic_status.config import Settings
from epic_status.api import create_app
from epic_status.rates import board, collect
from epic_status.rates.config import RatesConfig
from epic_status.rates.sign import fmt_ts
from epic_status.render import render_rates

from .conftest import NOW
from .test_rates_collect import Runner, mock, paths, runner  # noqa: F401 - pytest fixtures


def health(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "as_of": fmt_ts(NOW),
        "epic": {"usd": 0.98, "status": "ok"},
        "sources": [
            {"id": "nonkyc", "kind": "epic", "ok": True, "last_ok": fmt_ts(NOW)},
            {"id": "kraken", "kind": "crypto", "ok": True, "last_ok": fmt_ts(NOW)},
            {"id": "meta", "kind": "meta", "ok": False, "last_ok": None},
        ],
    }
    base.update(over)
    return base


def failing(sid: str, last_ok_ago_s: float | None) -> dict[str, Any]:
    last = None if last_ok_ago_s is None else fmt_ts(NOW - timedelta(seconds=last_ok_ago_s))
    return {"id": sid, "kind": "crypto", "ok": False, "last_ok": last, "last_error": "HTTP 503"}


def test_problem_thresholds(cfg: RatesConfig) -> None:
    a = cfg.alarms
    assert board.problems(health(), NOW, a) == {}
    assert set(board.problems(None, NOW, a)) == {"files"}
    old = fmt_ts(NOW - timedelta(seconds=a.files_old_s + 1))
    assert set(board.problems(health(as_of=old), NOW, a)) == {"files"}
    ok_age = fmt_ts(NOW - timedelta(seconds=a.files_old_s - 1))
    assert board.problems(health(as_of=ok_age), NOW, a) == {}
    assert set(board.problems(health(epic={"usd": 0.9, "status": "stale"}), NOW, a)) == {"epic"}
    assert set(board.problems(health(epic={"usd": None, "status": "stale"}), NOW, a)) == {"epic"}
    assert board.problems(health(epic={"usd": 0.9, "status": "degraded"}), NOW, a) == {}
    srcs = [failing("kraken", a.source_down_s - 60), failing("bitstamp", a.source_down_s + 60),
            failing("coinbase", None)]
    got = board.problems(health(sources=srcs), NOW, a)
    assert set(got) == {"source:bitstamp", "source:coinbase"}
    assert got["source:bitstamp"] == "bitstamp down 61 min: HTTP 503"
    assert "never answered" in got["source:coinbase"]


def test_chart() -> None:
    assert board.chart(None) is None
    assert board.chart({"v": [1.0, None]}) is None
    c = board.chart({"start": 0, "step": 3600, "v": [1.0, 1.2, None, 0.9, 1.1]}, "7 days")
    assert c is not None
    assert c["d"].startswith("M0.0 ") and c["d"].count("M") == 2      # a gap starts a new run
    assert c["area"].count("Z") == 2
    assert c["lo"] == "$0.9000" and c["hi"] == "$1.2000" and c["change"] == "+10.0%"
    assert c["start"] == "1 Jan 1970" and c["when"] == "in 7 days"
    assert c["label"] == "EPIC in USD over 7 days: +10.0%, from $0.9000 to $1.2000"
    assert board.chart({"v": [1.0, 1.0]}, "all time", whole=True)["when"] == "all time"  # type: ignore[index]


def test_formats() -> None:
    assert board.fmt_epic(0.98114) == "$0.9811" and board.fmt_epic(1234.5) == "$1,234.50"
    assert board.fmt_epic(None) == "–"
    cases = {0.860123: "0.86012", 148.3245: "148.32", 21563.2: "21,563", 0.0000189391: "0.00001894",
             1522.04: "1,522.0", 9.99996: "10.000", 100000.4: "100,000", 0.0: "0"}
    for x, want in cases.items():
        assert board.fmt_value(x) == want, x
    assert board.fmt_value(None) == board.fmt_value(float("nan")) == "–"
    assert [board.fmt_age(s) for s in (None, -5, 3, 45, 300, 7300, 200000)] == \
        ["never", "now", "now", "45 s", "5 min", "2 h", "2 d"]
    assert board.ago(3) == "now" and board.ago(None) == "never" and board.ago(300) == "5 min ago"


def test_error_words() -> None:
    words = {"HTTP 429": "Rate limited", "HTTP 503": "HTTP 503", "ReadTimeout": "Timed out",
             "ConnectTimeout": "Timed out", "ConnectError": "No connection", "answer too large": "Bad answer",
             "parse: no field 'x' at <html>": "Bad answer", "no attempt": "No answer", None: "No answer",
             "<script>alert(1)</script>": "No answer"}
    for raw, want in words.items():
        assert board.error_word(raw) == want, raw
    for reason, word in board.REASONS.items():
        m = board._markets({"markets_detail": [{"id": "nonkyc:EPIC_USDT", "used": False, "reason": reason}]})
        assert m[0]["word"] == "Left out" and m[0]["sub"] == word and m[0]["state"] == "degraded"
    m = board._markets({"markets_detail": [{"id": "nonkyc:EPIC_USDT", "used": False, "reason": "new_one"}]})
    assert m[0]["word"] == "No answer" and m[0]["sub"] == "" and m[0]["state"] == "down"


def test_a_market_warns_only_after_the_outage_threshold() -> None:
    def row(**m: Any) -> dict[str, Any]:
        return board._markets({"markets_detail": [{"id": "nonkyc:EPIC_XMR", "used": False, **m}]})[0]
    brief = row(reason="spread", out_s=180)
    assert (brief["state"], brief["word"], brief["sub"]) == ("healthy", "Trading", "Not in the price for 3 min")
    assert not brief["spread_off"]
    assert row(reason=None, out_s=1799)["state"] == "healthy"          # no answer, briefly
    long = row(reason="spread", out_s=board.OUTAGE_S)
    assert (long["state"], long["word"], long["sub"]) == ("degraded", "Left out", "Spread too wide")
    assert long["spread_off"]
    assert row(reason=None, out_s=1800)["state"] == "down"
    assert row(reason="spread")["state"] == "degraded"                 # no out_s: an older file
    used = board._markets({"markets_detail": [{"id": "nonkyc:EPIC_XMR", "used": True, "note": "xmr_via_leg"}]})[0]
    assert (used["word"], used["sub"]) == ("Trading", "XMR via the exchange")


def test_a_source_fails_only_after_the_outage_threshold() -> None:
    def src(**s: Any) -> dict[str, Any]:
        h = {"sources": [{"id": "kraken", "kind": "crypto", "ok": False, "last_error": "ReadTimeout", **s}]}
        return board._sources(h, None)[0]
    seen = fmt_ts(NOW - timedelta(minutes=5))
    assert src(last_ok=seen, failing_s=300)["ok"]
    assert src(last_ok=seen, failing_s=300)["why"] == ""
    down = src(last_ok=seen, failing_s=1800)
    assert not down["ok"] and down["why"] == "Timed out"
    assert not src(last_ok=seen)["ok"]                    # no failing_s: an older file
    assert not src(failing_s=60)["ok"]                    # never answered


def _settings(tmp_path: Path, out: Path) -> Settings:
    return Settings(db=tmp_path / "s.db", prober_id="t", rates_dir=out)


def _csp_safe(html: str) -> None:
    assert " style=" not in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)


def _hero(h: dict[str, Any] | None, tmp_path: Path, now: datetime = NOW) -> dict[str, Any]:
    out = tmp_path / "hero"
    out.mkdir(exist_ok=True)
    if h is None:
        (out / "health.json").unlink(missing_ok=True)
    else:
        (out / "health.json").write_text(json.dumps(h))
    v = board.view(out, now)
    return v["hero"] if v["available"] else {}


def two_markets(used: int) -> dict[str, Any]:
    return {"markets_detail": [
        {"id": "nonkyc:EPIC_USDT", "usd": 0.98, "used": True, "volume_usd": 900},
        {"id": "nonkyc:EPIC_XMR", "usd": 0.97, "used": used > 1, "volume_usd": 100,
         "reason": None if used > 1 else "split"}]}


def test_verdict_order(tmp_path: Path) -> None:
    """Missing files, then stopped, then the price status: the first that applies wins."""
    assert _hero(None, tmp_path) == {}
    stopped = health(as_of=fmt_ts(NOW - timedelta(seconds=board.FRESH_S)),
                     epic={"usd": 0.98, "status": "stale"})
    h = _hero(stopped, tmp_path)
    assert (h["tone"], h["dot"]) == ("bad", "down")
    assert h["second"] == "The rates have stopped updating. The last update was 10 min ago." and h["old"]
    h = _hero(health(as_of=None), tmp_path)
    assert h["second"] == "The rates have stopped updating. The last update time is unknown."
    h = _hero(health(epic={"usd": None, "status": "stale"}), tmp_path)
    assert (h["tone"], h["price"]) == ("info", "–")
    assert h["second"] == "There is no EPIC price yet. No market has given a price."
    h = _hero(health(epic={"usd": 0.98, "status": "stale", "as_of": fmt_ts(NOW - timedelta(minutes=25))}), tmp_path)
    assert (h["tone"], h["dot"]) == ("bad", "down")
    assert h["second"] == "No market has given a price for 25 min. The last price is shown."
    h = _hero(health(epic={"usd": 0.98, "status": "degraded", **two_markets(1)}), tmp_path)
    assert (h["tone"], h["dot"], h["second"]) == ("warn", "degraded", "1 of 2 markets is trading.")
    assert h["detail"] == ""          # the meta source is not listed, so nothing is failing
    h = _hero(health(epic={"usd": 0.98, "status": "degraded", "held": True, **two_markets(1)}), tmp_path)
    assert h["second"] == "A large price move is waiting for confirmation."
    h = _hero(health(epic={"usd": 0.98, "status": "ok", "change_24h": 0.0123, **two_markets(2)}), tmp_path)
    assert (h["tone"], h["dot"], h["price"], h["change"]) == ("ok", "healthy", "$0.9800", "+1.2%")
    assert h["second"] == "Both markets are trading. All 2 sources answer."
    h = _hero(health(epic={"usd": 0.98, "status": "ok", **two_markets(2)},
                     sources=[{"id": "kraken", "kind": "crypto", "ok": False, "last_error": "ReadTimeout"},
                              {"id": "nonkyc", "kind": "epic", "ok": True}]), tmp_path)
    assert h["second"] == "Both markets are trading." and h["detail"] == "Kraken is not answering."
    assert (h["answering"], h["sources"]) == (1, 2)


def _series(n: int, filled: int) -> dict[str, Any]:
    return {"start": 1764720000, "step": 3600, "v": [1.0 + i / 100 if i >= n - filled else None for i in range(n)]}


def _write_history(out: Path, series: dict[str, Any]) -> None:
    (out / "history").mkdir(parents=True, exist_ok=True)
    payload = {"series": series}
    env = {"payloadType": "x", "payload": base64.b64encode(json.dumps(payload).encode()).decode(), "signatures": []}
    (out / "history" / "usd.json").write_text(json.dumps(env))


def test_range_choice(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "health.json").write_text(json.dumps(health()))
    v = board.view(out, NOW)
    assert v["ranges"] == [] and v["chart"] is None            # no history: no nav, no chart
    assert board.usable(_series(30, 10)) and not board.usable(_series(30, 9)) and not board.usable(_series(3, 1))
    _write_history(out, {"1d": _series(24, 24), "7d": _series(42, 42), "30d": _series(30, 30),
                         "1y": _series(365, 200), "all": _series(10, 2)})

    def current(range_: str | None) -> list[str]:
        return [g["key"] for g in board.view(out, NOW, range_=range_)["ranges"] if g["current"]]

    assert current(None) == ["30d"]                    # the default
    assert current("1y") == ["1y"] and current("7d") == ["7d"]
    assert current("all") == ["30d"]                   # asked for, but not enough history
    assert current("bogus") == current("<x>") == ["30d"]
    usable = {g["key"]: g["usable"] for g in board.view(out, NOW)["ranges"]}
    assert usable == {"1d": True, "7d": True, "30d": True, "1y": True, "all": False}
    assert board.view(out, NOW, range_="1y")["chart"]["when"] == "in 1 year"
    _write_history(out, {"1d": _series(24, 24), "30d": _series(30, 3)})
    assert current(None) == ["1d"]                     # no default range usable: the first that is


async def test_rates_page_after_a_collector_run(tmp_path: Path, runner: Runner, paths: collect.Paths,  # noqa: F811
                                                mock: respx.MockRouter) -> None:  # noqa: F811
    await runner()
    html = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=NOW + timedelta(seconds=30))
    _csp_safe(html)
    assert '<a href="/market" aria-current="page">Market</a>' in html
    assert "<b>EPIC/USDT</b><span>NonKYC</span>" in html and "<b>EPIC/XMR</b>" in html
    assert re.search(r'class="hero tone-(ok|warn) has-qc rt-hero"', html)
    assert re.search(r"\$0\.9\d{3}", html)
    assert re.search(r'Updated (now|\d+ s ago), <time datetime="[^"]+">\d\d:\d\d:\d\d UTC</time>', html)
    for name in ("NonKYC", "Kraken", "Frankfurter", "European Central Bank", "Narodowy Bank Polski", "CoinGecko"):
        assert f"<b>{name}</b>" in html, name
    assert 'class="rt-cur"' in html and 'data-rates-filter hidden' in html
    # Country flags in the list are the small PNGs; only the round coin marks stay SVG.
    assert 'src="/static/flags-small/us.png" width="20" height="15"' in html
    assert all(f.startswith("crypto-") for f in re.findall(r'src="/static/flags/([a-z-]+)\.svg"', html))
    assert "Free for anyone" in html and 'href="https://nonkyc.io"' in html
    line = board.price_line(paths.out)
    assert line is not None and re.fullmatch(r"\$0\.9\d{3}", line["price"]) and line["status"] == "ok"


async def test_rates_page_for_an_unsigned_instance(tmp_path: Path, cfg: RatesConfig, paths: collect.Paths,  # noqa: F811
                                                   mock: respx.MockRouter) -> None:  # noqa: F811
    await Runner(cfg, paths, None)()
    html = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=NOW + timedelta(seconds=30))
    _csp_safe(html)
    assert "<b>EPIC/USDT</b><span>NonKYC</span>" in html and "plain JSON, not signed" in html
    assert "DSSE" not in html and "BT Labs" not in html
    assert board.is_signed(paths.out / "latest.json") is False
    line = board.price_line(paths.out)
    assert line is not None and line["price"].startswith("$0.9")


async def test_rates_page_for_a_signed_instance_names_the_key(tmp_path: Path, runner: Runner,  # noqa: F811
                                                              paths: collect.Paths,
                                                              mock: respx.MockRouter) -> None:  # noqa: F811
    await runner()
    assert board.is_signed(paths.out / "latest.json") is True
    html = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=NOW + timedelta(seconds=30))
    assert "are signed (DSSE, Ed25519); check them against the operator&#39;s rates key" in " ".join(html.split())


def test_rates_page_without_health(tmp_path: Path) -> None:
    s = _settings(tmp_path, tmp_path / "none")
    html = render_rates(snapshot=None, settings=s, now=NOW)
    _csp_safe(html)
    assert "hero tone-info rt-hero" in html and "Use the rates" in html
    assert "rt-price" not in html and "rt-cur" not in html
    assert board.price_line(s.rates_dir) is None
    # Other files present, health.json missing: still the empty state.
    out = tmp_path / "out"
    _write_history(out, {"30d": _series(30, 30)})
    (out / "latest.json").write_text("{}")
    html = render_rates(snapshot=None, settings=_settings(tmp_path, out), now=NOW)
    assert "hero tone-info rt-hero" in html and "rt-chart" not in html


async def test_rates_page_globe_and_its_switch(tmp_path: Path, runner: Runner, paths: collect.Paths,  # noqa: F811
                                               mock: respx.MockRouter) -> None:  # noqa: F811
    await runner()
    now = NOW + timedelta(seconds=30)
    on = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=now)
    _csp_safe(on)
    # The panel waits for the globe in its shape, with an empty disc where it will be.
    assert re.search(r'<div class="qc rt-world is-pending" data-rates-globe data-globe-src="/static/globe\.json\?v=\w+">', on)
    assert '<div class="rg-wait" aria-hidden="true"><span></span></div>' in on
    assert re.search(r'<link rel="stylesheet" href="/static/globe\.css\?v=\w+" />', on)
    assert re.search(r'<script src="/static/globe\.js\?v=\w+" defer></script>', on)

    # Off: nothing of the globe is sent, and the list of prices it would draw over stays.
    s = Settings(db=tmp_path / "s.db", prober_id="t", rates_dir=paths.out, rates_globe_enabled=False)
    off = render_rates(snapshot=None, settings=s, now=now)
    _csp_safe(off)
    assert "globe" not in off
    assert "is-pending" not in off and "rg-wait" not in off
    assert '<div class="qc rt-world">' in off and 'class="rt-world-list"' in off
    assert off.count('class="rt-cur"') == on.count('class="rt-cur"')


def test_page_with_a_chart_and_notes(tmp_path: Path) -> None:
    out = tmp_path / "out"
    h = health(fx={"date": "2026-12-02", "currencies": 160, "sources": {"frankfurter": 150, "nbp": 10},
                   "old": {"ars": 9}, "notes": {"NGN": "held: 25% jump"}},
               epic={"usd": 0.98, "status": "degraded", "held": True, "markets": 1, "markets_detail": [
                   {"id": "nonkyc:EPIC_XMR", "usd": None, "used": False, "reason": "split"}]},
               sources=[{"id": "nonkyc", "kind": "epic", "ok": True, "last_ok": fmt_ts(NOW), "age_s": 40},
                        {"id": "ecb", "kind": "fx", "ok": False, "last_error": "HTTP 429",
                         "backoff_until": fmt_ts(NOW + timedelta(minutes=20))},
                        {"id": "nbp", "kind": "fx", "ok": True, "last_ok": fmt_ts(NOW), "age_s": 3}])
    _write_history(out, {"7d": _series(42, 42)})
    (out / "health.json").write_text(json.dumps(h))
    html = render_rates(snapshot=None, settings=_settings(tmp_path, out), now=NOW)
    _csp_safe(html)
    assert 'class="mn-line rt-line" d="M0.0' in html
    assert '<a href="?range=7d#rt-price" aria-current="true">' in html
    assert '<span aria-disabled="true" title="Not enough history yet">' in html
    assert "A large price move is waiting for confirmation." in html
    assert "<b>Left out</b><span>Price too far from the other</span>" in html
    assert "European Central Bank is not answering." in html
    assert "Rate limited, paused until 09:40 UTC" in html and "HTTP 429</" not in html
    assert "<b>10 currencies</b>" in html and "<b>Check only</b>" in html     # NBP counted, ECB not
    assert "hero tone-warn rt-hero" in html              # no currency rates: no world panel


async def test_rates_route_takes_a_range(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "health.json").write_text(json.dumps(health(as_of=fmt_ts(datetime.now(UTC)))))
    _write_history(out, {"30d": _series(30, 30), "1y": _series(365, 365)})
    app = create_app(Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml",
                              rates_dir=out))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        for q, want in (("", "30d"), ("?range=1y", "1y"), ("?range=nope", "30d"), ("?range=" + "x" * 500, "30d")):
            r = await c.get("/market" + q)
            assert r.status_code == 200, q
            assert f'<a href="?range={want}#rt-price" aria-current="true">' in r.text, q
            _csp_safe(r.text)


async def test_the_old_rates_paths_redirect_to_market(tmp_path: Path) -> None:
    app = create_app(Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml",
                              rates_dir=tmp_path / "out"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        for old, new in (("/rates", "/market"), ("/rates?range=1y", "/market?range=1y"), ("/rates/ok", "/market/ok")):
            r = await c.get(old)
            assert r.status_code == 301, old
            assert r.headers["location"] == new, old


# ---------------------------------------------------------------------------- /market/ok

def _write_out(out: Path, *, files_age_s: float = 0, latest_age_s: float | None = None,
               **over: Any) -> None:
    """health.json stamped `files_age_s` ago and a latest.json with that mtime (or
    `latest_age_s`), against the real clock: the route reads the time itself."""
    now = datetime.now(UTC)
    h = health(as_of=fmt_ts(now - timedelta(seconds=files_age_s)),
               sources=[{"id": "nonkyc", "kind": "epic", "ok": True, "last_ok": fmt_ts(now)}])
    h.update(over)
    out.mkdir(parents=True, exist_ok=True)
    (out / "health.json").write_text(json.dumps(h))
    (out / "latest.json").write_text("{}")
    mtime = now.timestamp() - (files_age_s if latest_age_s is None else latest_age_s)
    os.utime(out / "latest.json", (mtime, mtime))


async def _get_ok(tmp_path: Path, out: Path) -> httpx.Response:
    app = create_app(Settings(db=tmp_path / "s.db", prober_id="t", targets_file=tmp_path / "t.toml",
                              rates_dir=out))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
        return await c.get("/market/ok")


async def test_rates_ok_healthy(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _write_out(out, files_age_s=30)
    r = await _get_ok(tmp_path, out)
    assert r.status_code == 200 and r.text == "ok\n"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["content-type"].startswith("text/plain")


async def test_rates_ok_each_problem(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    down = {"id": "kraken", "kind": "crypto", "ok": False, "last_error": "HTTP 503",
            "last_ok": fmt_ts(now - timedelta(seconds=3600 + 120))}
    brief = dict(down, id="bitstamp", last_ok=fmt_ts(now - timedelta(seconds=600)))
    cases: list[tuple[dict[str, Any], str]] = [
        ({"epic": {"usd": 0.98, "status": "stale"}}, "EPIC price is stale"),
        ({"epic": {"usd": None, "status": "stale"}}, "EPIC price is stale"),
        ({"sources": [down, brief]}, "kraken down 62 min: HTTP 503"),
        ({"files_age_s": 601, "latest_age_s": 30}, "rates files not updated (last run 10 min ago)"),
        ({"latest_age_s": 660}, "latest.json not updated for 11 min"),
    ]
    for i, (over, want) in enumerate(cases):
        out = tmp_path / f"out{i}"
        _write_out(out, **over)
        r = await _get_ok(tmp_path, out)
        assert r.status_code == 503, want
        assert r.text == want + "\n"
        assert r.headers["cache-control"] == "no-store"


async def test_rates_ok_missing_files(tmp_path: Path) -> None:
    r = await _get_ok(tmp_path, tmp_path / "none")
    assert r.status_code == 503 and r.text == "rates directory missing\n"
    out = tmp_path / "empty"
    out.mkdir()
    r = await _get_ok(tmp_path, out)
    assert r.status_code == 503
    assert r.text == "rates health.json is missing or unreadable; latest.json missing\n"
