"""`config/rates.toml`, read into typed models."""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from ..config import REPO_ROOT

CONFIG_FILE = REPO_ROOT / "config" / "rates.toml"
CRYPTO = ("BTC", "ETH", "LTC", "SOL", "XMR", "USDT", "USDC")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Http(_Strict):
    user_agent: str
    timeout_s: float
    tries: int
    backoff_429_s: float
    backoff_429_max_s: float


class Market(_Strict):
    id: str
    venue: str
    symbol: str
    quote: str
    via: str | None = None


class Rules(_Strict):
    fresh_trade_s: float
    max_spread: float
    max_trade_age_s: float
    min_volume_usd: float
    usdt_peg_tolerance: float
    outlier_mad: float
    outlier_min: float
    split: float
    max_weight: float
    jump: float
    jump_runs: int
    window: int
    window_max_age_s: float
    stale_s: float
    outage_s: float = 1800.0


class Epic(_Strict):
    markets: tuple[Market, ...]
    legs: tuple[Market, ...] = ()
    rules: Rules


class NonKyc(_Strict):
    market_url: str
    candles_url: str


class Coinbase(_Strict):
    url: str
    products: dict[str, str]


class Kraken(_Strict):
    url: str
    pairs: dict[str, str]
    query: str


class Bitstamp(_Strict):
    url: str
    pairs: dict[str, str]


class Frankfurter(_Strict):
    url: str
    every_s: float
    fresh_s: float
    max_date_age_days: int


class Ecb(_Strict):
    url: str
    hist_url: str
    publish_utc: str
    retry_s: float


class Nbp(_Strict):
    url: str
    publish_utc: str
    retry_s: float


class CoinGecko(_Strict):
    url: str
    every_s: float


class Sources(_Strict):
    nonkyc: NonKyc
    coinbase: Coinbase
    kraken: Kraken
    bitstamp: Bitstamp
    frankfurter: Frankfurter
    ecb: Ecb
    nbp: Nbp
    coingecko: CoinGecko


class Peg(_Strict):
    anchor: str
    factor: float


class Fx(_Strict):
    agree: float
    jump: float
    age_note_days: int
    no_rate: tuple[str, ...]
    pegs: dict[str, Peg]


class Publish(_Strict):
    latest_days: float
    history_days: float
    currencies_days: float
    currencies_refresh_days: float
    legacy_codes: tuple[str, ...]


class Alarms(_Strict):
    source_down_s: float
    files_old_s: float


class RatesConfig(_Strict):
    http: Http
    epic: Epic
    sources: Sources
    fx: Fx
    publish: Publish
    alarms: Alarms


def load(path: Path = CONFIG_FILE) -> RatesConfig:
    with path.open("rb") as fh:
        return RatesConfig.model_validate(tomllib.load(fh))
