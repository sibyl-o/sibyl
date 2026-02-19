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
from typing import Any

import pandas as pd

from sibyl.domains.crypto.data.schema import (
    FearGreedPoint,
    FundingRate,
    MacroPoint,
    OpenInterestBar,
    PriceBar,
    VolPoint,
)

logger = logging.getLogger(__name__)


class CryptoDataStore:
    """Read/write crypto OHLCV data as parquet files."""

    def __init__(self, data_dir: str | Path = "data/crypto") -> None:
        self._dir = Path(data_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._query_engine: Any | None = None

    @property
    def data_dir(self) -> Path:
        """Return the data directory path."""
        return self._dir

    @property
    def query_engine(self) -> Any:
        """Lazy-init DuckDB query engine. Returns None if duckdb unavailable."""
        if self._query_engine is None:
            try:
                from sibyl.integrations.duckdb_store import DuckDBQueryEngine

                self._query_engine = DuckDBQueryEngine(self._dir)
            except ImportError:
                return None
        return self._query_engine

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

    # ── Generic parquet helpers ────────────────────────────

    def _save_df(
        self, path: Path, new_df: pd.DataFrame, timestamp_col: str = "timestamp",
    ) -> int:
        """Merge-save a DataFrame to parquet, deduplicating by timestamp."""
        if new_df.empty:
            return 0

        new_df[timestamp_col] = pd.to_datetime(new_df[timestamp_col], utc=True)

        if path.exists():
            existing = pd.read_parquet(path)
            combined = pd.concat([existing, new_df], ignore_index=True)
            combined = combined.drop_duplicates(subset=[timestamp_col], keep="last")
            combined = combined.sort_values(timestamp_col).reset_index(drop=True)
        else:
            combined = new_df.sort_values(timestamp_col).reset_index(drop=True)

        combined.to_parquet(path, index=False)
        logger.info("Saved %d rows to %s", len(combined), path)
        return len(combined)

    def _load_df(
        self,
        path: Path,
        columns: list[str],
        start: datetime | None = None,
        end: datetime | None = None,
        timestamp_col: str = "timestamp",
    ) -> pd.DataFrame:
        """Load a parquet file with optional time filtering."""
        if not path.exists():
            return pd.DataFrame(columns=columns)

        df = pd.read_parquet(path)
        df[timestamp_col] = pd.to_datetime(df[timestamp_col], utc=True)

        if start is not None:
            start_ts = pd.Timestamp(start)
            if start_ts.tzinfo is None and df[timestamp_col].dt.tz is not None:
                start_ts = start_ts.tz_localize("UTC")
            df = df[df[timestamp_col] >= start_ts]
        if end is not None:
            end_ts = pd.Timestamp(end)
            if end_ts.tzinfo is None and df[timestamp_col].dt.tz is not None:
                end_ts = end_ts.tz_localize("UTC")
            df = df[df[timestamp_col] <= end_ts]

        return df.reset_index(drop=True)

    # ── Funding rates ──────────────────────────────────────

    def _funding_path(self, asset: str) -> Path:
        return self._dir / f"{asset.upper()}_funding.parquet"

    def save_funding_rates(self, asset: str, rates: list[FundingRate]) -> int:
        """Save funding rates to parquet, returns total rows."""
        if not rates:
            return 0
        df = pd.DataFrame(
            {"timestamp": [r.timestamp for r in rates], "rate": [r.rate for r in rates]},
        )
        return self._save_df(self._funding_path(asset), df)

    def load_funding_rates(
        self, asset: str, start: datetime | None = None, end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load funding rates. Columns: timestamp, rate."""
        return self._load_df(
            self._funding_path(asset), ["timestamp", "rate"], start, end,
        )

    # ── Open interest ──────────────────────────────────────

    def _oi_path(self, asset: str) -> Path:
        return self._dir / f"{asset.upper()}_oi.parquet"

    def save_open_interest(self, asset: str, bars: list[OpenInterestBar]) -> int:
        """Save open interest to parquet, returns total rows."""
        if not bars:
            return 0
        df = pd.DataFrame(
            {"timestamp": [b.timestamp for b in bars], "oi": [b.oi for b in bars]},
        )
        return self._save_df(self._oi_path(asset), df)

    def load_open_interest(
        self, asset: str, start: datetime | None = None, end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load open interest. Columns: timestamp, oi."""
        return self._load_df(
            self._oi_path(asset), ["timestamp", "oi"], start, end,
        )

    # ── Implied vol ────────────────────────────────────────

    def _iv_path(self, asset: str) -> Path:
        return self._dir / f"{asset.upper()}_iv.parquet"

    def save_iv(self, asset: str, points: list[VolPoint]) -> int:
        """Save IV/vol points to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {"timestamp": [p.timestamp for p in points], "vol": [p.vol for p in points]},
        )
        return self._save_df(self._iv_path(asset), df)

    def load_iv(
        self, asset: str, start: datetime | None = None, end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load IV history. Columns: timestamp, vol."""
        return self._load_df(
            self._iv_path(asset), ["timestamp", "vol"], start, end,
        )

    # ── Macro series ───────────────────────────────────────

    def _macro_path(self, series_id: str) -> Path:
        return self._dir / f"macro_{series_id}.parquet"

    def save_macro(self, series_id: str, points: list[MacroPoint]) -> int:
        """Save macro data points to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {"timestamp": [p.timestamp for p in points], "value": [p.value for p in points]},
        )
        return self._save_df(self._macro_path(series_id), df)

    def load_macro(
        self, series_id: str, start: datetime | None = None, end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load macro series. Columns: timestamp, value."""
        return self._load_df(
            self._macro_path(series_id), ["timestamp", "value"], start, end,
        )

    # ── Fear & Greed Index ──────────────────────────────────

    def _fear_greed_path(self) -> Path:
        return self._dir / "fear_greed.parquet"

    def save_fear_greed(self, points: list[FearGreedPoint]) -> int:
        """Save Fear & Greed data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [p.timestamp for p in points],
                "value": [p.value for p in points],
                "classification": [p.classification for p in points],
            },
        )
        return self._save_df(self._fear_greed_path(), df)

    def load_fear_greed(
        self, start: datetime | None = None, end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load Fear & Greed data. Columns: timestamp, value, classification."""
        return self._load_df(
            self._fear_greed_path(),
            ["timestamp", "value", "classification"],
            start, end,
        )
