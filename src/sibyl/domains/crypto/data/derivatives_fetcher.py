"""Fetch funding rates and open interest from OKX (primary) and Bybit (fallback).

Both exchanges provide free public APIs, are US-accessible, and require no auth.

Usage:
    fetcher = DerivativesFetcher()
    rates = await fetcher.fetch_funding_rates("BTC", start, end)
    oi = await fetcher.fetch_open_interest("BTC", start, end)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import FundingRate, OpenInterestBar
from sibyl.domains.crypto.data.validation import (
    BybitFundingRateEntry,
    BybitOpenInterestEntry,
    OKXFundingRateEntry,
    OKXOpenInterestEntry,
    validate_rows,
)

logger = logging.getLogger(__name__)

OKX_BASE = "https://www.okx.com"
BYBIT_BASE = "https://api.bybit.com"

_INST_MAP = {"BTC": "BTC-USDT-SWAP", "ETH": "ETH-USDT-SWAP"}
_BYBIT_SYMBOL_MAP = {"BTC": "BTCUSDT", "ETH": "ETHUSDT"}


class DerivativesFetcher:
    """Fetch funding rates and open interest from OKX with Bybit fallback."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._okx = httpx.AsyncClient(base_url=OKX_BASE, timeout=timeout)
        self._bybit = httpx.AsyncClient(base_url=BYBIT_BASE, timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._okx.aclose()
        await self._bybit.aclose()

    async def fetch_funding_rates(
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[FundingRate]:
        """Fetch historical funding rates.  OKX primary, Bybit fallback."""
        try:
            return await self._fetch_okx_funding(asset, start, end)
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("OKX funding failed (%s), trying Bybit", exc)
        try:
            return await self._fetch_bybit_funding(asset, start, end)
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.error("Bybit funding also failed: %s", exc)
            return []

    async def fetch_open_interest(
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[OpenInterestBar]:
        """Fetch historical open interest.  OKX primary, Bybit fallback."""
        try:
            return await self._fetch_okx_oi(asset, start, end)
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("OKX OI failed (%s), trying Bybit", exc)
        try:
            return await self._fetch_bybit_oi(asset, start, end)
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.error("Bybit OI also failed: %s", exc)
            return []

    # ── OKX ────────────────────────────────────────────────

    async def _fetch_okx_funding(
        self,
        asset: str,
        start: datetime | None,
        end: datetime | None,
    ) -> list[FundingRate]:
        inst_id = _INST_MAP.get(asset.upper())
        if inst_id is None:
            raise ValueError(f"Unknown asset: {asset!r}")

        # OKX returns max 100 records per page (newest first).
        # Omit date filters — 100 records ≈ 33 days, sufficient for features.
        params: dict[str, str] = {"instId": inst_id}

        await self._limiter.acquire()
        resp = await self._okx.get(
            "/api/v5/public/funding-rate-history",
            params=params,
        )
        if await self._limiter.handle_response(resp):
            await self._limiter.acquire()
            resp = await self._okx.get(
                "/api/v5/public/funding-rate-history",
                params=params,
            )
        resp.raise_for_status()
        data = resp.json().get("data", [])

        validated, stats = validate_rows(
            data,
            OKXFundingRateEntry,
            source=f"okx_funding_{asset}",
        )
        self._last_validation_stats = stats

        rates: list[FundingRate] = []
        for item in validated:
            ts = datetime.fromtimestamp(int(item.fundingTime) / 1000, tz=UTC)
            rates.append(FundingRate(timestamp=ts, rate=float(item.fundingRate)))

        rates.sort(key=lambda r: r.timestamp)
        logger.info(
            "OKX: fetched %d funding rates for %s [validated: %d/%d, invalid: %d]",
            len(rates),
            asset,
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return rates

    async def _fetch_okx_oi(
        self,
        asset: str,
        start: datetime | None,
        end: datetime | None,
    ) -> list[OpenInterestBar]:
        inst_id = _INST_MAP.get(asset.upper())
        if inst_id is None:
            raise ValueError(f"Unknown asset: {asset!r}")

        # OKX rubik endpoint: valid periods are 5m/15m/30m/1H/2H/4H (no 1D).
        # Returns array rows: [ts, oi_contracts, oi_coins, notional_value].
        # Max 100 records per page; 4H → ~16 days.  Omit date filters for latest.
        params: dict[str, str] = {"instId": inst_id, "period": "4H"}

        await self._limiter.acquire()
        resp = await self._okx.get(
            "/api/v5/rubik/stat/contracts/open-interest-history",
            params=params,
        )
        if await self._limiter.handle_response(resp):
            await self._limiter.acquire()
            resp = await self._okx.get(
                "/api/v5/rubik/stat/contracts/open-interest-history",
                params=params,
            )
        resp.raise_for_status()
        data = resp.json().get("data", [])

        validated, stats = validate_rows(
            data,
            OKXOpenInterestEntry,
            source=f"okx_oi_{asset}",
            from_raw=True,
        )
        self._last_validation_stats = stats

        bars: list[OpenInterestBar] = []
        for item in validated:
            ts = datetime.fromtimestamp(item.timestamp_ms / 1000, tz=UTC)
            bars.append(OpenInterestBar(timestamp=ts, oi=item.oi_contracts))

        bars.sort(key=lambda b: b.timestamp)
        logger.info(
            "OKX: fetched %d OI bars for %s [validated: %d/%d, invalid: %d]",
            len(bars),
            asset,
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return bars

    # ── Bybit ──────────────────────────────────────────────

    async def _fetch_bybit_funding(
        self,
        asset: str,
        start: datetime | None,
        end: datetime | None,
    ) -> list[FundingRate]:
        symbol = _BYBIT_SYMBOL_MAP.get(asset.upper())
        if symbol is None:
            raise ValueError(f"Unknown asset: {asset!r}")

        params: dict[str, str | int] = {
            "category": "linear",
            "symbol": symbol,
            "limit": 200,
        }
        if start:
            params["startTime"] = int(start.timestamp() * 1000)
        if end:
            params["endTime"] = int(end.timestamp() * 1000)

        await self._limiter.acquire()
        resp = await self._bybit.get(
            "/v5/market/funding/history",
            params=params,
        )
        if await self._limiter.handle_response(resp):
            await self._limiter.acquire()
            resp = await self._bybit.get(
                "/v5/market/funding/history",
                params=params,
            )
        resp.raise_for_status()
        items = resp.json().get("result", {}).get("list", [])

        validated, stats = validate_rows(
            items,
            BybitFundingRateEntry,
            source=f"bybit_funding_{asset}",
        )
        self._last_validation_stats = stats

        rates: list[FundingRate] = []
        for item in validated:
            ts = datetime.fromtimestamp(
                int(item.fundingRateTimestamp) / 1000,
                tz=UTC,
            )
            rates.append(FundingRate(timestamp=ts, rate=float(item.fundingRate)))

        rates.sort(key=lambda r: r.timestamp)
        logger.info(
            "Bybit: fetched %d funding rates for %s [validated: %d/%d, invalid: %d]",
            len(rates),
            asset,
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return rates

    async def _fetch_bybit_oi(
        self,
        asset: str,
        start: datetime | None,
        end: datetime | None,
    ) -> list[OpenInterestBar]:
        symbol = _BYBIT_SYMBOL_MAP.get(asset.upper())
        if symbol is None:
            raise ValueError(f"Unknown asset: {asset!r}")

        params: dict[str, str | int] = {
            "category": "linear",
            "symbol": symbol,
            "intervalTime": "1D",
            "limit": 200,
        }
        if start:
            params["startTime"] = int(start.timestamp() * 1000)
        if end:
            params["endTime"] = int(end.timestamp() * 1000)

        await self._limiter.acquire()
        resp = await self._bybit.get(
            "/v5/market/open-interest",
            params=params,
        )
        if await self._limiter.handle_response(resp):
            await self._limiter.acquire()
            resp = await self._bybit.get(
                "/v5/market/open-interest",
                params=params,
            )
        resp.raise_for_status()
        items = resp.json().get("result", {}).get("list", [])

        validated, stats = validate_rows(
            items,
            BybitOpenInterestEntry,
            source=f"bybit_oi_{asset}",
        )
        self._last_validation_stats = stats

        bars: list[OpenInterestBar] = []
        for item in validated:
            ts = datetime.fromtimestamp(int(item.timestamp) / 1000, tz=UTC)
            bars.append(OpenInterestBar(timestamp=ts, oi=float(item.openInterest)))

        bars.sort(key=lambda b: b.timestamp)
        logger.info(
            "Bybit: fetched %d OI bars for %s [validated: %d/%d, invalid: %d]",
            len(bars),
            asset,
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return bars
