"""Fetching for the collector: one User-Agent, timeouts, a size cap, retries, and a
backoff on 429 that outlives the run (it is kept in the store with the source's health).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from .config import Http

MAX_BYTES = 4 * 1024 * 1024


class FetchError(Exception):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


def build_client(cfg: Http, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": cfg.user_agent, "Accept": "application/json, application/xml;q=0.9, */*;q=0.5"},
        timeout=httpx.Timeout(cfg.timeout_s),
        follow_redirects=True,
        transport=transport,
    )


def _retry_after(value: str | None) -> float | None:
    if not value:
        return None
    if value.strip().isdigit():
        return float(value.strip())
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


@dataclass
class Fetcher:
    client: httpx.AsyncClient
    cfg: Http
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    pause_s: float = 2.0

    async def get(self, url: str, *, params: dict[str, str] | None = None, max_bytes: int = MAX_BYTES) -> bytes:
        """The body of a 200. Raises FetchError: a 429 at once (with Retry-After), other
        failures after `tries` attempts."""
        last = "no attempt"
        for attempt in range(max(1, self.cfg.tries)):
            if attempt:
                await self.sleep(self.pause_s * attempt)
            try:
                async with self.client.stream("GET", url, params=params) as resp:
                    if resp.status_code == 429:
                        raise FetchError("HTTP 429", _retry_after(resp.headers.get("retry-after")))
                    if resp.status_code != 200:
                        last = f"HTTP {resp.status_code}"
                        if resp.status_code in (400, 401, 403, 404, 410):
                            raise FetchError(last)
                        continue
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > max_bytes:
                            raise FetchError("answer too large")
                    return bytes(body)
            except httpx.HTTPError as exc:
                last = type(exc).__name__
        raise FetchError(last)
