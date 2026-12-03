"""DSSE envelopes: round trip, every rejection, keygen and key loading."""

from __future__ import annotations

import base64
import json
import os
import stat
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from epic_status.signed_public import Rejected, load_keyring
from epic_status.rates import sign

from .conftest import NOW


def ring_for(tmp_path: Path, *keys: tuple[Ed25519PrivateKey, int]) -> dict[str, dict[str, Any]]:
    entries = [{"keyid": sign.keyid_of(sign.public_raw(k)), "rank": rank,
                "public_key": base64.b64encode(sign.public_raw(k)).decode(), "label": f"k{rank}"}
               for k, rank in keys]
    path = tmp_path / "ring.json"
    path.write_text(json.dumps({"keys": entries}))
    return load_keyring(path)


def payload(serial: int = 100, days: float = 2, **extra: Any) -> dict[str, Any]:
    return {"schema": 1, "serial": serial, "issued_at": sign.fmt_ts(NOW),
            "expires_at": sign.fmt_ts(NOW + timedelta(days=days)), "rates": {"usd": 1.0}, **extra}


def test_round_trip(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    ring = ring_for(tmp_path, (key, 1))
    data = sign.envelope(payload(), sign.RATES_TYPE, key)
    got, state = sign.verify_bytes(data, sign.RATES_TYPE, ring, NOW)
    assert got["rates"] == {"usd": 1.0}
    assert state["serial"] == 100 and state["keyid"] == sign.keyid_of(sign.public_raw(key))
    env = json.loads(data)
    assert set(env) == {"payloadType", "payload", "signatures"} and b" " not in data


def test_rejections(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    ring = ring_for(tmp_path, (key, 1))
    good = sign.envelope(payload(), sign.RATES_TYPE, key)

    def reason(data: bytes, ptype: str = sign.RATES_TYPE, state: dict[str, Any] | None = None) -> str:
        with pytest.raises(Rejected) as exc:
            sign.verify_bytes(data, ptype, ring, NOW, state)
        return str(exc.value)

    assert reason(good, sign.HISTORY_TYPE) == "wrong_type"
    assert reason(sign.envelope(payload(), sign.RATES_TYPE, Ed25519PrivateKey.generate())) == "unknown_key"
    env = json.loads(good)
    body = base64.b64decode(env["payload"]).replace(b'"usd":1.0', b'"usd":2.0')
    env["payload"] = base64.b64encode(body).decode()
    assert reason(json.dumps(env).encode()) == "bad_signature"
    assert reason(b"{") == "malformed"
    expired = sign.envelope(payload(days=-1 / 24), sign.RATES_TYPE, key)
    assert reason(expired) == "malformed"     # expires before issued
    old = dict(payload(), issued_at=sign.fmt_ts(NOW - timedelta(days=3)),
               expires_at=sign.fmt_ts(NOW - timedelta(days=1)))
    assert reason(sign.envelope(old, sign.RATES_TYPE, key)) == "expired"
    assert reason(sign.envelope(payload(schema=2), sign.RATES_TYPE, key)) == "unsupported_schema"
    _, state = sign.verify_bytes(good, sign.RATES_TYPE, ring, NOW)
    assert reason(sign.envelope(payload(serial=99), sign.RATES_TYPE, key), state=state) == "rollback"
    other_same_serial = sign.envelope(payload(note="x"), sign.RATES_TYPE, key)
    assert reason(other_same_serial, state=state) == "rollback"
    big = sign.envelope(payload(pad="x" * 70000), sign.RATES_TYPE, key)
    assert reason(big) == "too_large"


def test_currencies_may_be_up_to_256_kib(tmp_path: Path, key: Ed25519PrivateKey) -> None:
    ring = ring_for(tmp_path, (key, 1))
    data = sign.envelope(payload(pad="x" * 100_000, days=365), sign.CURRENCIES_TYPE, key)
    assert 65536 < len(data) < 262144
    sign.verify_bytes(data, sign.CURRENCIES_TYPE, ring, NOW)


def test_keygen_and_load(tmp_path: Path) -> None:
    priv, pub, kid = sign.keygen(tmp_path / "k", "test-key")
    assert stat.S_IMODE(os.stat(priv).st_mode) == 0o600
    ring = load_keyring(pub)
    assert list(ring) == [kid] and ring[kid]["rank"] == 1
    key = sign.load_key(priv)
    assert sign.keyid_of(sign.public_raw(key)) == kid
    with pytest.raises(FileExistsError):
        sign.keygen(tmp_path / "k", "test-key")


def test_load_key_errors_hold_no_key_material(tmp_path: Path) -> None:
    with pytest.raises(sign.SigningKeyError, match="not readable"):
        sign.load_key(tmp_path / "missing.key")
    junk = tmp_path / "junk.key"
    junk.write_text("-----BEGIN PRIVATE KEY-----\nc2VjcmV0\n-----END PRIVATE KEY-----\n")
    with pytest.raises(sign.SigningKeyError) as exc:
        sign.load_key(junk)
    assert "c2VjcmV0" not in str(exc.value)
    from cryptography.hazmat.primitives.asymmetric import ec
    ecdsa = tmp_path / "ec.key"
    ecdsa.write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    with pytest.raises(sign.SigningKeyError, match="not Ed25519"):
        sign.load_key(ecdsa)


def test_default_key_path_from_systemd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    assert sign.default_key_path() is None
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(tmp_path))
    assert sign.default_key_path() == tmp_path / "signing.key"


def test_production_keyring() -> None:
    ring = load_keyring(Path(__file__).parent.parent / "fixtures" / "rates-keyring.json")
    assert ring["ba9b3e36819ce116"]["rank"] == 1
    for kid, entry in ring.items():
        assert sign.keyid_of(entry["raw"]) == kid
