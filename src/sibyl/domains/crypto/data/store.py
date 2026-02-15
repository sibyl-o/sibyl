"""Parquet-based storage for crypto price data.

Stores OHLCV data as parquet files in a configurable directory.
No PostgreSQL overhead — fast local reads for training and backtesting.

Usage:
    store = CryptoDataStore("data/crypto")
    store.save("BTC", "1d", bars)
    df = store.load("BTC", "1d")
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

from sibyl.domains.crypto.data.schema import PriceBar

logger = logging.getLogger(__name__)


class CryptoDataStore:
    """Read/write crypto OHLCV data as parquet files."""

    def __init__(self, data_dir: str | Path = "data/crypto") -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)

    def _path(self, asset: str, interval: str) -> Path:
        return self._dir / f"{asset.upper()}_{interval}.parquet"

    def save(self, asset: str, interval: str, bars: list[PriceBar]) -> int:
        """Save price bars to parquet, merging with existing data.

        Returns:
            Total number of rows in the stored file.
        """
        if not bars:
            return 0

        new_df = pd.DataFrame(
            {
                "timestamp": [b.timestamp for b in bars],
                "open": [b.open for b in bars],
                "high": [b.high for b in bars],
                "low": [b.low for b in bars],
                "close": [b.close for b in bars],
                "volume": [b.volume for b in bars],
            }
        )
        new_df["timestamp"] = pd.to_datetime(new_df["timestamp"], utc=True)

        path = self._path(asset, interval)
        if path.exists():
            existing = pd.read_parquet(path)
            combined = pd.concat([existing, new_df], ignore_index=True)
            combined = combined.drop_duplicates(subset=["timestamp"], keep="last")
            combined = combined.sort_values("timestamp").reset_index(drop=True)
        else:
            combined = new_df.sort_values("timestamp").reset_index(drop=True)

        combined.to_parquet(path, index=False)
        logger.info("Saved %d rows to %s", len(combined), path)
        return len(combined)

    def load(
        self,
        asset: str,
        interval: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load price data from parquet.

        Args:
            asset: "BTC" or "ETH".
            interval: Candle interval.
            start: Filter rows >= start.
            end: Filter rows <= end.

        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume.
        """
        path = self._path(asset, interval)
        if not path.exists():
            return pd.DataFrame(
                columns=["timestamp", "open", "high", "low", "close", "volume"]
            )

        df = pd.read_parquet(path)
        df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)

        if start is not None:
            start_ts = pd.Timestamp(start)
            if start_ts.tzinfo is None and df["timestamp"].dt.tz is not None:
                start_ts = start_ts.tz_localize("UTC")
            df = df[df["timestamp"] >= start_ts]
        if end is not None:
            end_ts = pd.Timestamp(end)
            if end_ts.tzinfo is None and df["timestamp"].dt.tz is not None:
                end_ts = end_ts.tz_localize("UTC")
            df = df[df["timestamp"] <= end_ts]

        return df.reset_index(drop=True)

    def has_data(self, asset: str, interval: str) -> bool:
        """Check if data exists for an asset/interval."""
        return self._path(asset, interval).exists()

    def row_count(self, asset: str, interval: str) -> int:
        """Return number of stored rows."""
        path = self._path(asset, interval)
        if not path.exists():
            return 0
        return len(pd.read_parquet(path))
