"""Fetch BTC/ETH/SOL/AVAX OHLCV data from Binance.US public API (no auth).

Usage:
    fetcher = CryptoDataFetcher()
    bars = await fetcher.fetch_klines("BTC", "1d", start, end)
    intra = await fetcher.fetch_klines("SOL", "5m", start, end)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.validation import BinanceKline, ValidationStats, validate_rows
from sibyl.log_config import log_timing

logger = logging.getLogger(__name__)

BINANCE_BASE = "https://api.binance.us"
KLINES_ENDPOINT = "/api/v3/klines"

# Binance.US symbol mapping. SOL/AVAX added 2026-05-09 per ADR-004
# multi-domain fan-out — altcoins were research-only before, but
# the prediction-market scanner now needs intraday quotes for them.
_SYMBOLS = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "SOL": "SOLUSDT",
    "AVAX": "AVAXUSDT",
}

# Valid Binance kline intervals. 5m / 15m / 30m enabled for the
# microstructure-feature pipeline; daily ingest still uses 1d.
_VALID_INTERVALS = {"5m", "15m", "30m", "1h", "4h", "1d", "1w"}

# Max klines per request (Binance limit)
_MAX_KLINES = 1000


class CryptoDataFetcher:
    """Fetch OHLCV candles from Binance public klines API."""

    def __init__(self, *, timeout: float = 30.0) -> None:
        self._client = httpx.AsyncClient(
            base_url=BINANCE_BASE,
            timeout=timeout,
        )
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_klines(
        self,
        asset: str,
        interval: str = "1d",
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[PriceBar]:
        """Fetch OHLCV klines for an asset.

        Args:
            asset: "BTC" or "ETH".
            interval: Candle interval ("1h", "4h", "1d", "1w").
            start: Start time (inclusive). Defaults to 2020-01-01.
            end: End time (inclusive). Defaults to now.

        Returns:
            List of PriceBar sorted by timestamp ascending.
        """
        symbol = _SYMBOLS.get(asset.upper())
        if symbol is None:
            raise ValueError(f"Unknown asset: {asset!r}. Valid: {list(_SYMBOLS)}")
        if interval not in _VALID_INTERVALS:
            raise ValueError(f"Invalid interval: {interval!r}. Valid: {_VALID_INTERVALS}")

        if start is None:
            start = datetime(2020, 1, 1, tzinfo=UTC)
        if end is None:
            end = datetime.now(UTC)

        start_ms = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)

        all_bars: list[PriceBar] = []
        cumulative_stats = ValidationStats()
        cursor_ms = start_ms

        with log_timing(logger, "binance_klines", asset=asset, interval=interval):
            consecutive_429s = 0
            max_429_retries = 5
            while cursor_ms < end_ms:
                params: dict[str, Any] = {
                    "symbol": symbol,
                    "interval": interval,
                    "startTime": cursor_ms,
                    "endTime": end_ms,
                    "limit": _MAX_KLINES,
                }

                await self._limiter.acquire()
                resp = await self._client.get(KLINES_ENDPOINT, params=params)
                if await self._limiter.handle_response(resp):
                    consecutive_429s += 1
                    if consecutive_429s > max_429_retries:
                        logger.error(
                            "Binance klines: %d consecutive 429s for %s — aborting",
                            consecutive_429s,
                            asset,
                        )
                        break
                    continue  # retry on 429
                consecutive_429s = 0
                resp.raise_for_status()
                data = resp.json()

                if not data:
                    break

                validated, stats = validate_rows(
                    data,
                    BinanceKline,
                    source="binance_klines",
                    from_raw=True,
                )
                cumulative_stats.total_rows += stats.total_rows
                cumulative_stats.valid_rows += stats.valid_rows
                cumulative_stats.invalid_rows += stats.invalid_rows
                cumulative_stats.error_details.extend(stats.error_details)

                for kline in validated:
                    bar = PriceBar(
                        timestamp=datetime.fromtimestamp(
                            kline.timestamp_ms / 1000,
                            tz=UTC,
                        ),
                        open=kline.open,
                        high=kline.high,
                        low=kline.low,
                        close=kline.close,
                        volume=kline.volume,
                    )
                    all_bars.append(bar)

                # Move cursor past the last returned kline
                last_ts_ms = data[-1][0]
                if last_ts_ms <= cursor_ms:
                    break  # No progress — avoid infinite loop
                cursor_ms = last_ts_ms + 1

        logger.info(
            "Fetched %d %s klines for %s (%s to %s) [validated: %d/%d, invalid: %d]",
            len(all_bars),
            interval,
            asset,
            start.strftime("%Y-%m-%d"),
            end.strftime("%Y-%m-%d"),
            cumulative_stats.valid_rows,
            cumulative_stats.total_rows,
            cumulative_stats.invalid_rows,
        )
        self._last_validation_stats = cumulative_stats
        return all_bars
