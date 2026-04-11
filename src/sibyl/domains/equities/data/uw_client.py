"""Shared async HTTP client for the Unusual Whales API.

All UW fetchers (dark pool, options flow, congressional) share this
client for auth, rate limiting, and retry logic.

Requires ``UNUSUAL_WHALES_API_KEY`` env var (Bearer token).

UW standard tier: ~120 req/min.  We pace at 1.8 req/s (~108/min)
with burst=3 for safe headroom.

Usage:
    client = UnusualWhalesClient()
    data = await client.get("/darkpool/AAPL")
    await client.close()
"""

from __future__ import annotations

import logging
import os

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter

logger = logging.getLogger(__name__)

_BASE_URL = "https://api.unusualwhales.com/api"
_DEFAULT_RPS = 1.8  # ~108 req/min, under the 120/min limit
_DEFAULT_BURST = 3
_DEFAULT_TIMEOUT = 30.0
_MAX_RETRIES = 2


class UnusualWhalesClient:
    """Async HTTP client for the Unusual Whales API.

    Handles Bearer token auth, rate limiting (token bucket), and
    automatic 429 retry with exponential backoff via :class:`RateLimiter`.

    Graceful degradation: all methods return an empty dict on failure
    and log a warning.  Callers should never need to catch exceptions.

    Args:
        api_key: UW API key.  Falls back to ``UNUSUAL_WHALES_API_KEY``
                 env var if empty.
        requests_per_second: Sustained rate.  Default 1.8.
        burst: Semaphore size for concurrent requests.  Default 3.
        timeout: HTTP timeout in seconds.  Default 30.
        base_url: Override the API base URL (useful for testing).
    """

    def __init__(
        self,
        api_key: str = "",
        *,
        requests_per_second: float = _DEFAULT_RPS,
        burst: int = _DEFAULT_BURST,
        timeout: float = _DEFAULT_TIMEOUT,
        base_url: str = _BASE_URL,
    ) -> None:
        self._api_key = api_key or os.environ.get("UNUSUAL_WHALES_API_KEY", "")
        self._base_url = base_url.rstrip("/")
        headers: dict[str, str] = {
            "Accept": "application/json",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
            headers=headers,
        )
        self._limiter = RateLimiter(
            requests_per_second=requests_per_second,
            burst=burst,
        )

    @property
    def has_key(self) -> bool:
        """True if an API key was provided."""
        return bool(self._api_key)

    def require_key(self) -> None:
        """Raise if no API key is configured."""
        if not self._api_key:
            raise ValueError(
                "UNUSUAL_WHALES_API_KEY is required.  "
                "Set the env var or pass api_key= to the constructor."
            )

    async def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
    ) -> dict:
        """Make a rate-limited GET request.

        Args:
            path: API path (e.g. ``"/darkpool/AAPL"``).
            params: Optional query parameters.

        Returns:
            Parsed JSON response as a dict, or empty dict on error.
        """
        if not self._api_key:
            logger.warning("UW API key not configured; skipping %s", path)
            return {}
        url = path if path.startswith("/") else f"/{path}"

        for attempt in range(_MAX_RETRIES + 1):
            try:
                await self._limiter.acquire()
                resp = await self._client.get(url, params=params)

                if await self._limiter.handle_response(resp):
                    # 429 — the limiter slept; retry
                    logger.info("UW 429 on %s, retrying (attempt %d)", url, attempt + 1)
                    continue

                resp.raise_for_status()
                parsed = resp.json()
                # Some endpoints (e.g. /stock/{ticker}/flow-recent) return
                # a bare list instead of {"data": [...]}.  Normalize.
                if isinstance(parsed, list):
                    return {"data": parsed}
                return dict(parsed)

            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "UW API error %s %s: %s",
                    exc.response.status_code,
                    url,
                    exc.response.text[:200],
                )
                return {}
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("UW request failed %s: %s", url, exc)
                if attempt < _MAX_RETRIES:
                    continue
                return {}
            except Exception:
                logger.warning("UW unexpected error on %s", url, exc_info=True)
                return {}

        logger.warning("UW retries exhausted on %s after %d attempts", url, _MAX_RETRIES + 1)
        return {}

    async def close(self) -> None:
        """Close the underlying HTTP client. Safe to call multiple times."""
        if not self._client.is_closed:
            await self._client.aclose()
