"""Rolling OHLCV cache for crypto assets.

Maintains in-memory price DataFrames backed by CryptoDataStore (parquet).
Optionally refreshes from Binance via CryptoDataFetcher.

Usage:
    store = CryptoDataStore("data/crypto")
    service = CryptoPriceService(store)
    service.preload(["BTC", "ETH"])
    df = service.get_prices("BTC", lookback_bars=100)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.store import CryptoDataStore

logger = logging.getLogger(__name__)

# Minimum interval between refreshes per asset (seconds), keyed by bar interval.
# Shorter bars → more frequent refreshes to pick up new candles.
_COOLDOWN_BY_INTERVAL: dict[str, int] = {
    "1h": 60,
    "4h": 300,
    "1d": 300,
    "1w": 300,
}


class CryptoPriceService:
    """Maintains rolling OHLCV windows for crypto assets.

    get_prices() returns cached DataFrames for feature extraction.
    refresh() fetches new bars from Binance and appends to the store.
    preload() loads parquet data into memory at startup.
    """

    def __init__(
        self,
        store: CryptoDataStore,
        fetcher: CryptoDataFetcher | None = None,
        interval: str = "1d",
    ) -> None:
        self._store = store
        self._fetcher = fetcher
        self._interval = interval
        self._cache: dict[str, pd.DataFrame] = {}
        self._last_refresh: dict[str, datetime] = {}

    def get_prices(self, asset: str, lookback_bars: int = 100) -> pd.DataFrame:
        """Get OHLCV DataFrame for an asset.

        Returns the most recent `lookback_bars` from cache.
        Loads from parquet on first call if not preloaded.
        """
        asset = asset.upper()

        if asset not in self._cache:
            self._load_from_store(asset)

        df = self._cache.get(asset)
        if df is None or df.empty:
            return pd.DataFrame(
                columns=["timestamp", "open", "high", "low", "close", "volume"]
            )

        return df.tail(lookback_bars).reset_index(drop=True)

    async def refresh(self, asset: str) -> int:
        """Fetch latest bars from Binance and update store + cache.

        Returns number of new rows fetched. Respects cooldown.
        """
        asset = asset.upper()

        if self._fetcher is None:
            return 0

        # Check cooldown (interval-aware)
        now = datetime.now(UTC)
        cooldown = _COOLDOWN_BY_INTERVAL.get(self._interval, 300)
        last = self._last_refresh.get(asset)
        if last is not None:
            elapsed = (now - last).total_seconds()
            if elapsed < cooldown:
                return 0

        # Determine start time: day after last cached bar, or default
        start = None
        if asset in self._cache and not self._cache[asset].empty:
            last_ts = self._cache[asset]["timestamp"].max()
            start = last_ts.to_pydatetime()

        bars = await self._fetcher.fetch_klines(
            asset, self._interval, start=start,
        )

        if bars:
            self._store.save(asset, self._interval, bars)
            self._load_from_store(asset)  # Reload merged data
            logger.info("Refreshed %s: %d new bars", asset, len(bars))

        self._last_refresh[asset] = now
        return len(bars)

    def preload(self, assets: list[str]) -> None:
        """Load parquet data into memory cache for listed assets."""
        for asset in assets:
            asset = asset.upper()
            self._load_from_store(asset)
            n = len(self._cache.get(asset, []))
            logger.info("Preloaded %s: %d bars", asset, n)

    def _load_from_store(self, asset: str) -> None:
        """Load data from parquet store into memory cache."""
        df = self._store.load(asset, self._interval)
        if not df.empty:
            df = df.sort_values("timestamp").reset_index(drop=True)
        self._cache[asset] = df

    @property
    def cached_assets(self) -> list[str]:
        """List of assets currently in cache."""
        return [a for a, df in self._cache.items() if not df.empty]
