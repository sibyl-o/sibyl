"""Shared rate limiter for crypto data fetchers.

Provides both async and sync rate limiting with HTTP 429 detection and
exponential backoff.  Each fetcher class should create its own instance.

Usage (async):
    limiter = RateLimiter(requests_per_second=10, burst=5)
    await limiter.acquire()
    resp = await client.get(url)
    await limiter.handle_response(resp)  # auto-sleeps on 429

Usage (sync):
    limiter = SyncRateLimiter(requests_per_second=5, burst=3)
    limiter.acquire()
    resp = client.get(url)
    limiter.handle_response(resp)  # auto-sleeps on 429
"""

from __future__ import annotations

import asyncio
import logging
import time

import httpx

logger = logging.getLogger(__name__)

# Backoff constants
_INITIAL_BACKOFF = 1.0
_MAX_BACKOFF = 30.0
_BACKOFF_MULTIPLIER = 2.0
_DEFAULT_RETRY_AFTER = 5.0


def _loggable_url(resp: httpx.Response) -> str:
    """The request URL WITHOUT its query string. Some APIs (FRED) authenticate by query
    parameter, so the full URL would put the key in the log."""
    return str(resp.url).split("?", 1)[0]


class RateLimiter:
    """Async rate limiter with token bucket pacing and 429 backoff.

    Args:
        requests_per_second: Sustained request rate.  Default 10.
        burst: Maximum concurrent requests (semaphore size).  Default 5.
    """

    def __init__(
        self,
        requests_per_second: float = 10.0,
        burst: int = 5,
    ) -> None:
        self._min_interval = 1.0 / requests_per_second
        self._semaphore = asyncio.Semaphore(burst)
        self._last_request: float = 0.0
        self._backoff: float = _INITIAL_BACKOFF
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        """Wait until a request slot is available, respecting pacing."""
        await self._semaphore.acquire()
        try:
            async with self._lock:
                now = time.monotonic()
                elapsed = now - self._last_request
                if elapsed < self._min_interval:
                    await asyncio.sleep(self._min_interval - elapsed)
                self._last_request = time.monotonic()
        finally:
            self._semaphore.release()

    async def handle_response(self, resp: httpx.Response) -> bool:
        """Check for 429 and sleep if needed.

        Returns:
            True if the response was a 429 (caller should retry).
            False if the response is OK to process.
        """
        if resp.status_code != 429:
            # Reset backoff on success
            self._backoff = _INITIAL_BACKOFF
            return False

        retry_after = self._parse_retry_after(resp)
        sleep_time = retry_after if retry_after > 0 else self._backoff

        logger.warning(
            "HTTP 429 rate limited — backing off %.1fs (url=%s)",
            sleep_time,
            _loggable_url(resp),
        )
        await asyncio.sleep(sleep_time)

        # Escalate backoff for next 429 (capped)
        self._backoff = min(self._backoff * _BACKOFF_MULTIPLIER, _MAX_BACKOFF)
        return True

    @staticmethod
    def _parse_retry_after(resp: httpx.Response) -> float:
        """Extract Retry-After header value in seconds, or 0 if absent."""
        header = resp.headers.get("retry-after", "")
        if not header:
            return 0.0
        try:
            return float(header)
        except ValueError:
            return _DEFAULT_RETRY_AFTER


class SyncRateLimiter:
    """Synchronous rate limiter with pacing and 429 backoff.

    For use in sync fetchers (``CryptoSentimentFetcher``,
    ``NewsSentimentAnalyzer``).

    Args:
        requests_per_second: Sustained request rate.  Default 10.
    """

    def __init__(self, requests_per_second: float = 10.0) -> None:
        self._min_interval = 1.0 / requests_per_second
        self._last_request: float = 0.0
        self._backoff: float = _INITIAL_BACKOFF

    def acquire(self) -> None:
        """Block until a request slot is available."""
        now = time.monotonic()
        elapsed = now - self._last_request
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)
        self._last_request = time.monotonic()

    def handle_response(self, resp: httpx.Response) -> bool:
        """Check for 429 and sleep if needed.

        Returns True if caller should retry, False if OK.
        """
        if resp.status_code != 429:
            self._backoff = _INITIAL_BACKOFF
            return False

        header = resp.headers.get("retry-after", "")
        try:
            sleep_time = float(header) if header else self._backoff
        except ValueError:
            sleep_time = _DEFAULT_RETRY_AFTER

        logger.warning(
            "HTTP 429 rate limited — backing off %.1fs (url=%s)",
            sleep_time,
            _loggable_url(resp),
        )
        time.sleep(sleep_time)
        self._backoff = min(self._backoff * _BACKOFF_MULTIPLIER, _MAX_BACKOFF)
        return True
