"""Shared fixtures for the rates collector tests. No network: HTTP goes to respx."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from epic_status.rates.config import RatesConfig, load

FIXTURES = Path(__file__).parent / "fixtures"
#: The fixtures were captured a few minutes before this.
NOW = datetime(2026, 12, 3, 9, 20, 0, tzinfo=UTC)


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


@pytest.fixture
def cfg() -> RatesConfig:
    return load()


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()
