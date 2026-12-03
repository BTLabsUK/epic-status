"""DSSE envelopes for the rates files (signed-public-file format v1), and their check.

Signing: Ed25519 over PAE(payloadType, payload). The private key is read from a PEM
(PKCS8) file, by default `$CREDENTIALS_DIRECTORY/signing.key` as systemd's
`LoadCredential=` provides it. Neither the key nor its path's contents are ever logged.

`verify_file` checks a file the way a wallet does (FORMAT.md §5), for any payload type,
with the helpers of `signed_public` so the two readers cannot drift.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ..signed_public import MAX_BYTES, MAX_SIGNATURES, MAX_VALIDITY, Rejected, _b64d, _loads, _pae, _ts

# Wire-format identifiers, fixed by the published format: a wallet that checks these files
# compares the payload type byte for byte, so they are not branding and must not change.
RATES_TYPE = "application/vnd.btlabs.rates+json"
CURRENCIES_TYPE = "application/vnd.btlabs.currencies+json"
HISTORY_TYPE = "application/vnd.btlabs.rates-history+json"

#: currencies.json may be larger than the general 64 KiB (the rates contract allows up to 256 KiB).
MAX_BYTES_BY_TYPE = {RATES_TYPE: MAX_BYTES, CURRENCIES_TYPE: 262144, HISTORY_TYPE: MAX_BYTES}


class SigningKeyError(Exception):
    """The signing key could not be loaded. The message never holds key material."""


def keyid_of(raw_pub: bytes) -> str:
    return hashlib.sha256(raw_pub).hexdigest()[:16]


def public_raw(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def default_key_path() -> Path | None:
    creds = os.environ.get("CREDENTIALS_DIRECTORY")
    return Path(creds) / "signing.key" if creds else None


def load_key(path: Path) -> Ed25519PrivateKey:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise SigningKeyError(f"signing key not readable ({type(exc).__name__})") from None
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except (ValueError, TypeError):
        raise SigningKeyError("signing key is not an unencrypted PEM private key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise SigningKeyError("signing key is not Ed25519")
    return key


def fmt_ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def dumps(obj: Any) -> bytes:
    """Compact UTF-8 JSON. Floats are written by Python's repr (shortest round-trip)."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def envelope(payload: dict[str, Any], payload_type: str, key: Ed25519PrivateKey) -> bytes:
    body = dumps(payload)
    sig = key.sign(_pae(payload_type, body))
    env = {
        "payloadType": payload_type,
        "payload": base64.b64encode(body).decode("ascii"),
        "signatures": [{"keyid": keyid_of(public_raw(key)), "sig": base64.b64encode(sig).decode("ascii")}],
    }
    return dumps(env)


def keygen(out: Path, label: str, rank: int = 1) -> tuple[Path, Path, str]:
    """A new key: `<label>.key` (PEM PKCS8, mode 0600) and `<label>.pub.json` (keyring entry)."""
    key = Ed25519PrivateKey.generate()
    raw = public_raw(key)
    kid = keyid_of(raw)
    out.mkdir(parents=True, exist_ok=True)
    priv = out / f"{label}.key"
    pub = out / f"{label}.pub.json"
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    fd = os.open(priv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(pem)
    entry = {"keyid": kid, "rank": rank, "public_key": base64.b64encode(raw).decode("ascii"), "label": label}
    pub.write_text(json.dumps({"keys": [entry]}, indent=2) + "\n", "utf-8")
    return priv, pub, kid


def verify_bytes(
    data: bytes,
    payload_type: str,
    ring: dict[str, dict[str, Any]],
    now: datetime,
    state: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """FORMAT.md §5 for one file. Returns (payload, new state {serial, keyid, digest,
    revoked}); raises `Rejected(reason)`."""
    if len(data) > MAX_BYTES_BY_TYPE.get(payload_type, MAX_BYTES):
        raise Rejected("too_large")
    try:
        env = _loads(data.decode("utf-8"))
        ptype, b64payload, sigs = env["payloadType"], env["payload"], env["signatures"]
        if not isinstance(ptype, str) or not isinstance(sigs, list):
            raise ValueError
        body = _b64d(b64payload)
        if not 1 <= len(sigs) <= MAX_SIGNATURES:
            raise ValueError
        parsed = []
        for s in sigs:
            if not isinstance(s["keyid"], str):
                raise ValueError
            raw_sig = _b64d(s["sig"])
            if len(raw_sig) != 64:
                raise ValueError
            parsed.append((s["keyid"], raw_sig))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise Rejected("malformed") from None
    if ptype != payload_type:
        raise Rejected("wrong_type")
    stored_revoked = set(state["revoked"]) if state else set()
    trusted = {k: v for k, v in ring.items() if k not in stored_revoked}
    candidates = [(k, sig) for k, sig in parsed if k in trusted]
    if not candidates:
        raise Rejected("unknown_key")
    message = _pae(ptype, body)
    signer: str | None = None
    for kid, sig in candidates:
        try:
            Ed25519PublicKey.from_public_bytes(trusted[kid]["raw"]).verify(sig, message)
        except InvalidSignature:
            continue
        if signer is None or trusted[kid]["rank"] > trusted[signer]["rank"]:
            signer = kid
    if signer is None:
        raise Rejected("bad_signature")
    try:
        payload = _loads(body.decode("utf-8"))
        if not isinstance(payload, dict) or type(payload.get("schema")) is not int:
            raise ValueError
        serial = payload["serial"]
        if type(serial) is not int or not 1 <= serial <= 2**53 - 1:
            raise ValueError
        issued, expires = _ts(payload["issued_at"]), _ts(payload["expires_at"])
        if not issued < expires <= issued + MAX_VALIDITY:
            raise ValueError
        revoked_keys = payload.get("revoked_keys", [])
        if not isinstance(revoked_keys, list):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError, UnicodeDecodeError):
        raise Rejected("malformed") from None
    if payload["schema"] != 1:
        raise Rejected("unsupported_schema")
    if expires <= now:
        raise Rejected("expired")
    revoked = set(stored_revoked)
    for k in revoked_keys:
        if isinstance(k, str) and k in ring and ring[k]["rank"] < ring[signer]["rank"]:
            revoked.add(k)
    digest = hashlib.sha256(body).hexdigest()
    if state and state["keyid"] in ring and state["keyid"] not in revoked:
        if serial < state["serial"] or (serial == state["serial"] and digest != state["digest"]):
            raise Rejected("rollback")
    return payload, {"serial": serial, "keyid": signer, "digest": digest, "revoked": sorted(revoked)}


def expiry(now: datetime, days: float) -> datetime:
    return now + timedelta(days=days)
