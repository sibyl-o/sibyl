"""Fetch implied volatility from Deribit public API.

Deribit provides free, US-accessible endpoints for:
  - Current ATM IV from the DVOL volatility index
  - Historical realized volatility series

Usage:
    fetcher = IVFetcher()
    iv = await fetcher.fetch_current_iv("BTC")  # annualized
    history = await fetcher.fetch_historical_vol("BTC")
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import VolPoint

logger = logging.getLogger(__name__)

DERIBIT_BASE = "https://www.deribit.com"

_CURRENCY_MAP = {"BTC": "BTC", "ETH": "ETH"}


class IVFetcher:
    """Fetch implied and historical volatility from Deribit."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(base_url=DERIBIT_BASE, timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_current_iv(self, asset: str) -> float | None:
        """Fetch current ATM implied volatility (annualized fraction).

        Uses Deribit's DVOL volatility index (30-day constant-maturity
        implied vol) via ``public/get_volatility_index_data``. The perpetual
        ticker this previously read has NO ``mark_iv`` field (that is an
        options-ticker field), so the old path silently returned None on
        every call — live IV was never actually fetchable. DVOL is the
        purpose-built "current IV" measure, returned in PERCENT (e.g. 38.0
        for 38%); divide by 100 to store a fraction.

        Returns None on failure or for assets without a DVOL index
        (Deribit publishes DVOL for BTC/ETH only).
        """
        currency = _CURRENCY_MAP.get(asset.upper())
        if currency is None:
            logger.debug("No Deribit DVOL index for asset: %s", asset)
            return None

        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        params: dict[str, str | int] = {
            "currency": currency,
            # A 2h window at 1h resolution guarantees at least one closed row.
            "start_timestamp": now_ms - 2 * 3_600_000,
            "end_timestamp": now_ms,
            "resolution": "3600",
        }
        try:
            await self._limiter.acquire()
            resp = await self._client.get(
                "/api/v2/public/get_volatility_index_data",
                params=params,
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._client.get(
                    "/api/v2/public/get_volatility_index_data",
                    params=params,
                )
            resp.raise_for_status()
            # `or {}`/`or []`: Deribit error responses can carry "result": null
            # — a plain .get(..., {}) chain would AttributeError on None.
            data = (resp.json().get("result") or {}).get("data") or []
            if data:
                # Each row is [ts_ms, open, high, low, close] in percent.
                iv = float(data[-1][4]) / 100.0
                logger.info("Deribit: %s DVOL current IV = %.2f%%", asset, iv * 100)
                return iv
        except (
            httpx.HTTPStatusError,
            httpx.ConnectError,
            httpx.TimeoutException,
            # Malformed payload must degrade to the documented None, not
            # propagate: bad JSON (JSONDecodeError is a ValueError), a short
            # row (IndexError), or a non-numeric close (TypeError/ValueError).
            ValueError,
            TypeError,
            IndexError,
            KeyError,
        ) as exc:
            logger.warning("Deribit DVOL fetch failed: %s", exc)

        return None

    async def fetch_historical_vol(self, asset: str) -> list[VolPoint]:
        """Fetch historical volatility series from Deribit.

        Returns a list of (timestamp, annualized vol) sorted by time ascending.
        """
        currency = _CURRENCY_MAP.get(asset.upper())
        if currency is None:
            logger.warning("Unknown asset for historical vol: %s", asset)
            return []

        try:
            await self._limiter.acquire()
            resp = await self._client.get(
                "/api/v2/public/get_historical_volatility",
                params={"currency": currency},
            )
            if await self._limiter.handle_response(resp):
                await self._limiter.acquire()
                resp = await self._client.get(
                    "/api/v2/public/get_historical_volatility",
                    params={"currency": currency},
                )
            resp.raise_for_status()
            data = resp.json().get("result", [])
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Deribit historical vol fetch failed: %s", exc)
            return []

        points: list[VolPoint] = []
        for item in data:
            # Each item is [timestamp_ms, vol_as_percent] — Deribit returns
            # annualized historical vol as a percentage (e.g. 59.43 for 59.43%),
            # same convention as fetch_current_iv's mark_iv. Divide by 100 to
            # store as a fraction (0.5943), matching fetch_current_iv above.
            ts = datetime.fromtimestamp(item[0] / 1000, tz=UTC)
            vol = float(item[1]) / 100.0
            # Bounds check: IV should be non-negative and reasonable.
            # Values > 10.0 (1000%) or < 0 indicate bad data.
            if vol < 0.0 or vol > 10.0:
                logger.debug("Skipping outlier IV=%.4f at %s", vol, ts)
                continue
            points.append(VolPoint(timestamp=ts, vol=vol))

        points.sort(key=lambda p: p.timestamp)
        logger.info("Deribit: fetched %d historical vol points for %s", len(points), asset)
        return points
