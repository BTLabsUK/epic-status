"""The board's side of the rates: the problem thresholds, the monitor check at /rates/ok,
the Rates page and the board's price line."""

from __future__ import annotations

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
    c = board.chart({"start": 0, "step": 3600, "v": [1.0, 1.2, None, 0.9, 1.1]})
    assert c is not None
    assert c["d"].startswith("M0.0 ") and c["d"].count("M") == 2      # a gap starts a new run
    assert c["lo"] == "$0.9000" and c["hi"] == "$1.20" and c["change"] == "+10.0%"


def _settings(tmp_path: Path, out: Path) -> Settings:
    return Settings(db=tmp_path / "s.db", prober_id="t", rates_dir=out)


def _csp_safe(html: str) -> None:
    assert " style=" not in html
    assert not re.search(r"<script(?![^>]*\bsrc=)", html)


async def test_rates_page_after_a_run(tmp_path: Path, runner: Runner, paths: collect.Paths,  # noqa: F811
                                      mock: respx.MockRouter) -> None:  # noqa: F811
    await runner()
    html = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=NOW + timedelta(seconds=30))
    _csp_safe(html)
    assert 'aria-current="page">Rates' in html
    assert "NonKYC EPIC/USDT" in html and "NonKYC EPIC/XMR" in html
    assert re.search(r"<dt>EPIC</dt><dd class=\"num\">\$0\.9\d{3}</dd>", html)
    assert "CoinGecko says $0.9641" in html and "Compared only, never served" in html
    assert "Updated 30 s ago" in html and "2026-12-03 09:20:00 UTC" in html
    for s in ("nonkyc", "kraken", "frankfurter", "ecb", "nbp", "coingecko"):
        assert f'<th scope="row">{s}</th>' in html
    assert "Free to use, for anyone" in html and "Please credit the sources" in html
    assert 'href="https://nonkyc.io"' in html
    line = board.price_line(paths.out)
    assert line is not None and line["price"].startswith("$0.9") and line["status"] == "ok"


async def test_rates_page_for_an_unsigned_instance(tmp_path: Path, cfg: RatesConfig, paths: collect.Paths,  # noqa: F811
                                                   mock: respx.MockRouter) -> None:  # noqa: F811
    await Runner(cfg, paths, None)()
    html = render_rates(snapshot=None, settings=_settings(tmp_path, paths.out), now=NOW + timedelta(seconds=30))
    _csp_safe(html)
    assert "NonKYC EPIC/USDT" in html and "plain JSON, not signed" in html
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


def test_rates_page_without_output(tmp_path: Path) -> None:
    s = _settings(tmp_path, tmp_path / "none")
    html = render_rates(snapshot=None, settings=s, now=NOW)
    _csp_safe(html)
    assert "No rates yet" in html and "Free to use" in html
    assert board.price_line(s.rates_dir) is None


def test_page_with_a_chart_and_notes(tmp_path: Path) -> None:
    import base64
    out = tmp_path / "out"
    (out / "history").mkdir(parents=True)
    h = health(fx={"date": "2026-12-02", "currencies": 160, "sources": {"frankfurter": 150, "ecb": 10},
                   "old": {"ars": 9}, "notes": {"NGN": "held: 25% jump"}},
               epic={"usd": 0.98, "status": "degraded", "held": True, "markets": 1, "markets_detail": [
                   {"id": "nonkyc:EPIC_XMR", "usd": None, "used": False, "reason": "xmr_leg_off"}]})
    (out / "health.json").write_text(json.dumps(h))
    payload = {"series": {"7d": {"start": 0, "step": 3600, "v": [1.0, 1.1, 1.05]}}}
    env = {"payloadType": "x", "payload": base64.b64encode(json.dumps(payload).encode()).decode(), "signatures": []}
    (out / "history" / "usd.json").write_text(json.dumps(env))
    html = render_rates(snapshot=None, settings=_settings(tmp_path, out), now=NOW)
    _csp_safe(html)
    assert 'class="mn-line rt-line" d="M0.0' in html
    assert "being held" in html and "xmr leg off" in html and "ARS 9 d" in html and "NGN" in html
    assert "frankfurter 150, ecb 10" in html
    assert "rt-state-degraded" in html


# ---------------------------------------------------------------------------- /rates/ok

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
        return await c.get("/rates/ok")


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
