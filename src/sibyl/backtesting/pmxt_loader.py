"""Polymarket LOB data loader for backtesting.

Loads order book snapshots and trade data from parquet files for
replay-based fill simulation.

Data expected in ``data/pmxt/{condition_id}/`` with:
  - ``snapshots.parquet``: timestamp, bids_json, asks_json, mid_price, spread
  - ``trades.parquet``: timestamp, price, size, side

Reference: pmxt-polymarket-lob-data-backtest-replay [microstructure, P2].
"""

from __future__ import annotations

import bisect
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pandas as pd

from sibyl.markets.base import OrderBook, OrderBookLevel

logger = logging.getLogger(__name__)


def _ensure_utc(ts: datetime) -> pd.Timestamp:
    """Convert a datetime to a tz-aware UTC pd.Timestamp."""
    t = pd.Timestamp(ts)
    return t.tz_localize("UTC") if t.tzinfo is None else t


@dataclass
class PMXTConfig:
    """Configuration for PMXT data loading."""

    data_dir: str = "data/pmxt"
    snapshot_interval_s: int = 60


@dataclass
class PMXTMarketData:
    """Loaded LOB data for a single market."""

    condition_id: str
    token_id: str
    snapshots_df: pd.DataFrame  # timestamp, bids, asks, mid_price, spread
    trades_df: pd.DataFrame  # timestamp, price, size, side

    @property
    def time_range(self) -> tuple[datetime, datetime] | None:
        if self.snapshots_df.empty:
            return None
        min_ts = pd.Timestamp(self.snapshots_df["timestamp"].min()).to_pydatetime()
        max_ts = pd.Timestamp(self.snapshots_df["timestamp"].max()).to_pydatetime()
        return (min_ts, max_ts)


class PMXTDataLoader:
    """Load Polymarket LOB snapshot data from parquet files.

    Expected directory structure::

        data/pmxt/<condition_id>/
            snapshots.parquet
            trades.parquet

    Parameters
    ----------
    config : PMXTConfig | None
        Data directory and settings.
    """

    def __init__(self, config: PMXTConfig | None = None) -> None:
        self._config = config or PMXTConfig()
        self._data_dir = Path(self._config.data_dir)

    def list_markets(self) -> list[str]:
        """List available condition IDs."""
        if not self._data_dir.exists():
            return []
        return sorted(
            d.name
            for d in self._data_dir.iterdir()
            if d.is_dir() and (d / "snapshots.parquet").exists()
        )

    def load_market(
        self,
        condition_id: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> PMXTMarketData:
        """Load snapshot and trade data for a market.

        Parameters
        ----------
        condition_id : str
            Market condition ID (directory name).
        start, end : datetime | None
            Optional time range filter.
        """
        market_dir = self._data_dir / condition_id

        snap_path = market_dir / "snapshots.parquet"
        trade_path = market_dir / "trades.parquet"

        if not snap_path.exists():
            raise FileNotFoundError(f"No snapshot data at {snap_path}")

        snapshots_df = pd.read_parquet(snap_path)
        trades_df = pd.read_parquet(trade_path) if trade_path.exists() else pd.DataFrame()

        # Ensure timestamp column
        for df in [snapshots_df, trades_df]:
            if not df.empty and "timestamp" in df.columns:
                df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)

        # Filter time range
        if start is not None and not snapshots_df.empty:
            ts_start = _ensure_utc(start)
            snapshots_df = snapshots_df[snapshots_df["timestamp"] >= ts_start]
            if not trades_df.empty:
                trades_df = trades_df[trades_df["timestamp"] >= ts_start]

        if end is not None and not snapshots_df.empty:
            ts_end = _ensure_utc(end)
            snapshots_df = snapshots_df[snapshots_df["timestamp"] <= ts_end]
            if not trades_df.empty:
                trades_df = trades_df[trades_df["timestamp"] <= ts_end]

        return PMXTMarketData(
            condition_id=condition_id,
            token_id=condition_id,  # simplified
            snapshots_df=snapshots_df.reset_index(drop=True),
            trades_df=trades_df.reset_index(drop=True),
        )

    def snapshot_at(
        self,
        market_data: PMXTMarketData,
        timestamp: datetime,
    ) -> OrderBook:
        """Find the closest snapshot at or before ``timestamp``.

        Uses binary search (O(log n)) on the sorted timestamp index.
        """
        df = market_data.snapshots_df
        if df.empty:
            return OrderBook(contract_id=market_data.condition_id)

        ts_series = df["timestamp"]
        target = _ensure_utc(timestamp)

        # Binary search for rightmost <= target
        # Convert to list of pd.Timestamp so bisect can compare tz-aware objects
        timestamps = list(ts_series)
        idx = bisect.bisect_right(timestamps, target) - 1
        if idx < 0:
            idx = 0

        row = df.iloc[idx]
        return self._row_to_orderbook(row, market_data.condition_id)

    @staticmethod
    def _row_to_orderbook(row: pd.Series, contract_id: str) -> OrderBook:
        """Convert a snapshot row to an OrderBook."""
        bids: list[OrderBookLevel] = []
        asks: list[OrderBookLevel] = []

        # Parse bids/asks from JSON strings or lists
        for side_col, target_list, descending in [
            ("bids", bids, True),
            ("asks", asks, False),
        ]:
            if side_col in row.index:
                raw = row[side_col]
                if isinstance(raw, str):
                    levels = json.loads(raw)
                elif isinstance(raw, list):
                    levels = raw
                else:
                    continue

                for level in levels:
                    if isinstance(level, dict):
                        price = int(level.get("price", level.get("price_cents", 0)) or 0)
                        qty = int(level.get("quantity", level.get("size", 0)) or 0)
                    elif isinstance(level, (list, tuple)) and len(level) >= 2:
                        price, qty = int(level[0]), int(level[1])
                    else:
                        continue
                    target_list.append(OrderBookLevel(price_cents=price, quantity=qty))

                target_list.sort(
                    key=lambda lvl: lvl.price_cents,
                    reverse=descending,
                )

        return OrderBook(
            contract_id=contract_id,
            yes_bids=bids,
            yes_asks=asks,
        )
