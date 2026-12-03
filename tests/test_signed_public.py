"""The signed public file (donate address) and the donate page from the site file. Hermetic: no network."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from epic_status.config import Settings
from epic_status.render import render_donate
from epic_status.signed_public import Rejected, SignedPublic, extract_address, load_keyring, qr_svg, verify

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "btlabs-serial6.json"
KEYRING = FIXTURES / "btlabs-keyring.json"
PAYLOAD_TYPE = "application/vnd.btlabs.public+json"
ENTRY = "btlabs"
ADDRESS = "esWxboBPMgL4RqufRYcGUJ7t6YVWGvyuid6xRM62UkRzSb3jUcNK@epicbox.btlabs.uk"
NOW = datetime(2026, 11, 1, tzinfo=UTC)
URL = "https://example.test/btlabs.json"


@pytest.fixture
def envelope() -> bytes:
    return FIXTURE.read_bytes()


@pytest.fixture
def ring() -> dict:
    return load_keyring(KEYRING)


def _payload(envelope: bytes) -> dict:
    return json.loads(base64.b64decode(json.loads(envelope)["payload"]))


def _resign_less(envelope: bytes, mutate) -> bytes:
    """Change the payload without re-signing: the signature must no longer verify."""
    env = json.loads(envelope)
    payload = _payload(envelope)
    mutate(payload)
    env["payload"] = base64.b64encode(json.dumps(payload).encode()).decode()
    return json.dumps(env).encode()


def test_real_serial_6_envelope_verifies(envelope: bytes, ring: dict) -> None:
    payload, state = verify(envelope, ring, None, NOW, payload_type=PAYLOAD_TYPE)
    assert payload["serial"] == 6 == state["serial"]
    assert extract_address(payload, ENTRY) == ADDRESS


def test_tampered_payload_is_rejected(envelope: bytes, ring: dict) -> None:
    def swap(p: dict) -> None:
        p["donations"][0]["address"] = "es" + "1" * 50 + "@evil.example"

    with pytest.raises(Rejected, match="bad_signature"):
        verify(_resign_less(envelope, swap), ring, None, NOW, payload_type=PAYLOAD_TYPE)


def test_lower_serial_is_rejected(envelope: bytes, ring: dict) -> None:
    _, state = verify(envelope, ring, None, NOW, payload_type=PAYLOAD_TYPE)
    with pytest.raises(Rejected, match="rollback"):
        verify(envelope, ring, {**state, "serial": 7}, NOW, payload_type=PAYLOAD_TYPE)


def test_same_serial_other_digest_is_rejected(envelope: bytes, ring: dict) -> None:
    _, state = verify(envelope, ring, None, NOW, payload_type=PAYLOAD_TYPE)
    with pytest.raises(Rejected, match="rollback"):
        verify(envelope, ring, {**state, "digest": "0" * 64}, NOW, payload_type=PAYLOAD_TYPE)


def test_expired_unknown_key_and_revoked_key_are_rejected(envelope: bytes, ring: dict) -> None:
    with pytest.raises(Rejected, match="expired"):
        verify(envelope, ring, None, datetime(2027, 6, 1, tzinfo=UTC), payload_type=PAYLOAD_TYPE)
    with pytest.raises(Rejected, match="unknown_key"):
        verify(envelope, {}, None, NOW, payload_type=PAYLOAD_TYPE)
    signer = verify(envelope, ring, None, NOW, payload_type=PAYLOAD_TYPE)[1]["keyid"]
    with pytest.raises(Rejected, match="unknown_key"):
        verify(envelope, ring, {"serial": 1, "keyid": signer, "digest": "0" * 64, "revoked": [signer]}, NOW, payload_type=PAYLOAD_TYPE)


def test_wrong_payload_type_and_oversize(envelope: bytes, ring: dict) -> None:
    env = json.loads(envelope)
    env["payloadType"] = "application/vnd.btlabs.wallet-for-epic.update+json"
    with pytest.raises(Rejected, match="wrong_type"):
        verify(json.dumps(env).encode(), ring, None, NOW, payload_type=PAYLOAD_TYPE)
    with pytest.raises(Rejected, match="too_large"):
        verify(b" " * 70000, ring, None, NOW, payload_type=PAYLOAD_TYPE)


def _provider(tmp_path: Path, handler, **kw) -> SignedPublic:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SignedPublic(
        url=URL, fallback="esFALLBACK@epicbox.example", cache_path=tmp_path / "bp.json",
        keyring=load_keyring(KEYRING), payload_type=PAYLOAD_TYPE, entry_id=ENTRY,
        client=client, now=lambda: NOW, **kw,
    )


async def test_fetch_serves_and_caches_on_disk(tmp_path: Path, envelope: bytes) -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=envelope)

    now = [0.0]
    provider = _provider(tmp_path, handler, clock=lambda: now[0])
    assert await provider.address() == ADDRESS
    assert await provider.address() == ADDRESS
    assert len(calls) == 1  # served from memory within the ttl
    now[0] = 121
    assert await provider.address() == ADDRESS
    assert len(calls) == 2
    assert json.loads((tmp_path / "bp.json").read_text())["state"]["serial"] == 6


async def test_failure_falls_back_to_last_good_copy_from_disk(tmp_path: Path, envelope: bytes) -> None:
    ok = _provider(tmp_path, lambda r: httpx.Response(200, content=envelope))
    assert await ok.address() == ADDRESS

    # A new process, the file unreachable: the stored envelope is re-verified and used.
    down = _provider(tmp_path, lambda r: httpx.Response(503))
    assert await down.address() == ADDRESS

    # A garbage reply and a tampered reply do not displace it either.
    junk = _provider(tmp_path, lambda r: httpx.Response(200, content=b"<html>"))
    assert await junk.address() == ADDRESS
    bad = _resign_less(envelope, lambda p: p["donations"][0].update(address="es" + "1" * 50 + "@x.example"))
    forged = _provider(tmp_path, lambda r: httpx.Response(200, content=bad))
    assert await forged.address() == ADDRESS


async def test_tampered_disk_copy_is_ignored(tmp_path: Path, envelope: bytes) -> None:
    bad = _resign_less(envelope, lambda p: p["donations"][0].update(address="es" + "1" * 50 + "@x.example"))
    state = verify(envelope, load_keyring(KEYRING), None, NOW, payload_type=PAYLOAD_TYPE)[1]
    (tmp_path / "bp.json").write_text(json.dumps({"envelope": bad.decode(), "state": state}))
    provider = _provider(tmp_path, lambda r: httpx.Response(503))
    assert await provider.address() == "esFALLBACK@epicbox.example"


async def test_no_good_copy_uses_the_configured_address(tmp_path: Path) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    provider = _provider(tmp_path, boom)
    assert await provider.address() == "esFALLBACK@epicbox.example"


def test_qr_looks_like_the_site_ones_and_follows_the_address() -> None:
    svg = qr_svg(ADDRESS)
    assert 'class="segno"' in svg and 'class="qrline"' in svg and "#0b0d10" in svg
    assert qr_svg("esOTHER" + ADDRESS[7:]) != svg


SITE = """
donate_intro = "Thanks from Example."
[[donate]]
label = "Epicbox"
value = "esFALLBACK@epicbox.example"
note = "Send over Epicbox."
live = true
[[donate]]
label = "HTTPS"
value = "https://wallet.example.org"
[signed_public]
url = "https://example.test/public.json"
keyring = "ring.json"
payload_type = "application/vnd.example+json"
entry_id = "example"
"""


def _site_settings(tmp_path: Path) -> Settings:
    (tmp_path / "site.toml").write_text(SITE)
    (tmp_path / "ring.json").write_bytes(KEYRING.read_bytes())
    return Settings(db=tmp_path / "s.db", site_file=tmp_path / "site.toml")


def test_donate_page_follows_the_live_address_and_inlines_every_qr(tmp_path: Path) -> None:
    settings = _site_settings(tmp_path)
    html = render_donate(settings=settings, live_address=ADDRESS)
    assert ADDRESS in html and "esFALLBACK" not in html
    assert "https://wallet.example.org" in html and "Thanks from Example." in html
    assert html.count("data:image/svg+xml;base64,") == 2 and "/static/qr/" not in html
    assert "BT Labs" not in html
    # No accepted file yet: the value written in the site file is shown.
    assert "esFALLBACK@epicbox.example" in render_donate(settings=settings)


def test_the_site_file_resolves_its_keyring_next_to_itself(tmp_path: Path) -> None:
    settings = _site_settings(tmp_path)
    cfg = settings.site.signed_public
    assert cfg is not None and cfg.keyring == (tmp_path / "ring.json").resolve()
    assert set(load_keyring(cfg.keyring)) == {"3eb30c1e66220525", "f261b50cdc4dae34"}


def test_a_live_address_needs_a_signed_public_table(tmp_path: Path) -> None:
    (tmp_path / "site.toml").write_text('[[donate]]\nlabel = "E"\nvalue = "v"\nlive = true\n')
    with pytest.raises(ValueError, match="signed_public"):
        Settings(db=tmp_path / "s.db", site_file=tmp_path / "site.toml")


def test_no_site_file_means_no_donate_page_and_no_branding(tmp_path: Path) -> None:
    settings = Settings(db=tmp_path / "s.db")
    assert settings.site.donate == [] and settings.site.signed_public is None
    assert "BT Labs" not in render_donate(settings=settings)
