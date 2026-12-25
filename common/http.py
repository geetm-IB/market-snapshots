"""Shared async HTTP client: timeouts, retries with exponential backoff + jitter, per-host rate limits."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
RETRY_STATUS = {429, 500, 502, 503, 504}

# Requests per second per host. SEC allows 10/s: stay well under.
HOST_RATE_LIMITS: dict[str, float] = {
    "www.sec.gov": 5.0,
    "data.sec.gov": 5.0,
    "opendart.fss.or.kr": 2.0,
    "openapi.twse.com.tw": 1.0,
    "www.afm.nl": 0.2,
    "external-api.kalshi.com": 1.0,   # unauthenticated: 429s observed at 1.5-4 req/s; 429 slows it further
    "gamma-api.polymarket.com": 5.0,
    "clob.polymarket.com": 5.0,
    "data-api.polymarket.com": 5.0,
}


class _RateLimiter:
    """Minimum spacing between requests to one host. A 429 slows the host down (x2, up to 8x) and pauses it;
    each success afterwards eases the spacing back toward the configured rate."""

    MAX_SLOWDOWN = 8.0

    def __init__(self, rate: float) -> None:
        self.base_interval = 1.0 / rate
        self.min_interval = self.base_interval
        self._lock = asyncio.Lock()
        self._next = 0.0

    def penalize(self, pause: float) -> None:
        self.min_interval = min(self.min_interval * 2, self.base_interval * self.MAX_SLOWDOWN)
        self._next = max(self._next, time.monotonic() + pause)

    def relax(self) -> None:
        if self.min_interval > self.base_interval:
            self.min_interval = max(self.base_interval, self.min_interval * 0.95)

    async def wait(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if self._next > now:
                await asyncio.sleep(self._next - now)
            self._next = max(now, self._next) + self.min_interval


class HttpClient:
    def __init__(self, default_headers: dict[str, str] | None = None) -> None:
        self._client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            headers=default_headers or {"User-Agent": "watchlist-dashboard/0.1"},
            follow_redirects=True,
        )
        self._limiters: dict[str, _RateLimiter] = {}

    def _limiter(self, host: str) -> _RateLimiter | None:
        rate = HOST_RATE_LIMITS.get(host)
        if rate is None:
            return None
        if host not in self._limiters:
            self._limiters[host] = _RateLimiter(rate)
        return self._limiters[host]

    async def request(
        self,
        method: str,
        url: str,
        *,
        retries: int = 4,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        **kwargs: Any,
    ) -> httpx.Response:
        host = httpx.URL(url).host
        last_exc: Exception | None = None
        for attempt in range(max(retries, 8) + 1):   # extra attempts are only used for 429 (see below)
            limiter = self._limiter(host)
            if limiter:
                await limiter.wait()
            try:
                resp = await self._client.request(method, url, **kwargs)
                # rate limits get more patience than errors: up to 8 tries, waits up to a minute
                if resp.status_code in RETRY_STATUS and (attempt < retries or (resp.status_code == 429 and attempt < 8)):
                    if resp.status_code == 429:
                        # Rate limited: honour Retry-After, never retry sooner than 2 s, and slow the whole host.
                        delay = _retry_after(resp) or min(60.0, max(2.0, base_delay * 2 ** (attempt + 1) * random.uniform(0.5, 1.0)))
                        if limiter:
                            limiter.penalize(delay)
                    else:
                        delay = _retry_after(resp) or _backoff(attempt, base_delay, max_delay)
                    log.warning("%s %s -> %s, retry in %.1fs", method, url, resp.status_code, delay)
                    await asyncio.sleep(delay)
                    continue
                resp.raise_for_status()
                if limiter:
                    limiter.relax()
                return resp
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code not in RETRY_STATUS:
                    raise
                if attempt >= retries:
                    break
                delay = _backoff(attempt, base_delay, max_delay)
                log.warning("%s %s failed (%s), retry in %.1fs", method, url, exc, delay)
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()


def _backoff(attempt: int, base: float, cap: float) -> float:
    # "full jitter" exponential backoff
    return random.uniform(0, min(cap, base * (2**attempt)))


def _retry_after(resp: httpx.Response) -> float | None:
    val = resp.headers.get("Retry-After")
    if val and val.isdigit():
        return min(float(val), 300.0)
    return None
