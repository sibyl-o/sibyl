"""Parquet-based storage for crypto price data.

Stores OHLCV data as parquet files in a configurable directory.
No PostgreSQL overhead — fast local reads for training and backtesting.

Usage:
    store = CryptoDataStore("data/crypto")
    store.save("BTC", "1d", bars)
    df = store.load("BTC", "1d")
"""

from __future__ import annotations

import fcntl
import logging
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from sibyl.domains.crypto.data.schema import (
    CoinMetricsPoint,
    ExchangeFlowPoint,
    FearGreedPoint,
    FundingRate,
    MacroPoint,
    OnChainPoint,
    OpenInterestBar,
    OptionsChain,
    PriceBar,
    StablecoinSupplyPoint,
    TVLPoint,
    VolPoint,
)

logger = logging.getLogger(__name__)


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Acquire an exclusive file lock on *path*.lock for the duration of the block.

    The lock file is created if it does not exist.  The lock is always
    released in the ``finally`` block so that crashes cannot leave stale locks.
    """
    lock_path = path.with_name(path.name + ".lock")
    lock_fd = open(lock_path, "w")  # noqa: SIM115
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()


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
        with _file_lock(path):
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
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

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
        self,
        path: Path,
        new_df: pd.DataFrame,
        timestamp_col: str = "timestamp",
    ) -> int:
        """Merge-save a DataFrame to parquet, deduplicating by timestamp."""
        if new_df.empty:
            return 0

        new_df[timestamp_col] = pd.to_datetime(new_df[timestamp_col], utc=True)

        with _file_lock(path):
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
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load funding rates. Columns: timestamp, rate."""
        return self._load_df(
            self._funding_path(asset),
            ["timestamp", "rate"],
            start,
            end,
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
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load open interest. Columns: timestamp, oi."""
        return self._load_df(
            self._oi_path(asset),
            ["timestamp", "oi"],
            start,
            end,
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
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load IV history. Columns: timestamp, vol."""
        return self._load_df(
            self._iv_path(asset),
            ["timestamp", "vol"],
            start,
            end,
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
        self,
        series_id: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load macro series. Columns: timestamp, value."""
        return self._load_df(
            self._macro_path(series_id),
            ["timestamp", "value"],
            start,
            end,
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
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load Fear & Greed data. Columns: timestamp, value, classification."""
        return self._load_df(
            self._fear_greed_path(),
            ["timestamp", "value", "classification"],
            start,
            end,
        )

    # ── On-chain metrics ────────────────────────────────────

    def _onchain_path(self, metric: str) -> Path:
        return self._dir / f"onchain_{metric}.parquet"

    def save_onchain(self, metric: str, points: list[OnChainPoint]) -> int:
        """Save on-chain metric data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {"timestamp": [p.timestamp for p in points], "value": [p.value for p in points]},
        )
        return self._save_df(self._onchain_path(metric), df)

    def load_onchain(
        self,
        metric: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load on-chain metric. Columns: timestamp, value."""
        return self._load_df(
            self._onchain_path(metric),
            ["timestamp", "value"],
            start,
            end,
        )

    # ── Stablecoin supply ───────────────────────────────────

    def _stablecoin_path(self) -> Path:
        return self._dir / "stablecoin_supply.parquet"

    def save_stablecoin_supply(self, points: list[StablecoinSupplyPoint]) -> int:
        """Save stablecoin supply data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [p.timestamp for p in points],
                "total_supply_usd": [p.total_supply_usd for p in points],
            },
        )
        return self._save_df(self._stablecoin_path(), df)

    def load_stablecoin_supply(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load stablecoin supply. Columns: timestamp, total_supply_usd."""
        return self._load_df(
            self._stablecoin_path(),
            ["timestamp", "total_supply_usd"],
            start,
            end,
        )

    # ── TVL (Total Value Locked) ────────────────────────────

    def _tvl_path(self) -> Path:
        return self._dir / "tvl.parquet"

    def save_tvl(self, points: list[TVLPoint]) -> int:
        """Save TVL data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [p.timestamp for p in points],
                "tvl_usd": [p.tvl_usd for p in points],
            },
        )
        return self._save_df(self._tvl_path(), df)

    def load_tvl(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load TVL data. Columns: timestamp, tvl_usd."""
        return self._load_df(
            self._tvl_path(),
            ["timestamp", "tvl_usd"],
            start,
            end,
        )

    # ── Options chain ──────────────────────────────────────

    def _options_chain_path(self, asset: str) -> Path:
        return self._dir / f"{asset.upper()}_options_chain.parquet"

    def save_options_chain(self, asset: str, chains: list[OptionsChain]) -> int:
        """Save options chain snapshots to parquet, returns total rows."""
        if not chains:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [c.timestamp for c in chains],
                "total_oi": [c.total_oi for c in chains],
                "max_pain_strike": [c.max_pain_strike for c in chains],
                "net_gamma": [c.net_gamma for c in chains],
                "put_call_oi_ratio": [c.put_call_oi_ratio for c in chains],
            },
        )
        return self._save_df(self._options_chain_path(asset), df)

    def load_options_chain(
        self,
        asset: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load options chain data.

        Columns: timestamp, total_oi, max_pain_strike, net_gamma, put_call_oi_ratio.
        """
        return self._load_df(
            self._options_chain_path(asset),
            ["timestamp", "total_oi", "max_pain_strike", "net_gamma", "put_call_oi_ratio"],
            start,
            end,
        )

    # ── Trades (raw tick data) ────────────────────────────

    def _trades_path(self, asset: str) -> Path:
        trades_dir = self._dir / "trades"
        trades_dir.mkdir(parents=True, exist_ok=True)
        return trades_dir / f"{asset.upper()}_trades.parquet"

    def save_trades(
        self,
        asset: str,
        trades: list[Any],
    ) -> int:
        """Save raw trade ticks to parquet, returns total rows.

        Args:
            asset: "BTC" or "ETH".
            trades: List of Trade dataclass instances (from bar_aggregators).
        """
        if not trades:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [t.timestamp for t in trades],
                "price": [t.price for t in trades],
                "amount": [t.amount for t in trades],
                "direction": [t.direction for t in trades],
            },
        )
        path = self._trades_path(asset)
        df.to_parquet(path, index=False)
        logger.info("Saved %d trades to %s", len(df), path)
        return len(df)

    def load_trades(self, asset: str) -> list[Any] | None:
        """Load raw trade ticks from parquet.

        Returns list of Trade dataclass instances, or None if file missing.
        """
        path = self._trades_path(asset)
        if not path.exists():
            return None

        from sibyl.domains.crypto.data.bar_aggregators import Trade

        df = pd.read_parquet(path)
        return [
            Trade(
                timestamp=float(row["timestamp"]),
                price=float(row["price"]),
                amount=float(row["amount"]),
                direction=str(row["direction"]),
            )
            for _, row in df.iterrows()
        ]

    # ── Dollar bars (aggregated) ──────────────────────────

    def _dollar_bars_path(self, asset: str) -> Path:
        return self._dir / f"{asset.upper()}_dollar_bars.parquet"

    def save_dollar_bars(
        self,
        asset: str,
        bars: list[Any],
    ) -> int:
        """Save aggregated dollar bars to parquet, returns total rows.

        Args:
            asset: "BTC" or "ETH".
            bars: List of AggregatedBar dataclass instances (from bar_aggregators).
        """
        if not bars:
            return 0
        df = pd.DataFrame(
            {
                "start_ts": [b.start_ts for b in bars],
                "end_ts": [b.end_ts for b in bars],
                "open": [b.open for b in bars],
                "high": [b.high for b in bars],
                "low": [b.low for b in bars],
                "close": [b.close for b in bars],
                "volume": [b.volume for b in bars],
                "dollar_volume": [b.dollar_volume for b in bars],
                "n_trades": [b.n_trades for b in bars],
                "buy_volume_pct": [b.buy_volume_pct for b in bars],
            },
        )
        path = self._dollar_bars_path(asset)
        df.to_parquet(path, index=False)
        logger.info("Saved %d dollar bars to %s", len(df), path)
        return len(df)

    def load_dollar_bars(self, asset: str) -> list[Any] | None:
        """Load aggregated dollar bars from parquet.

        Returns list of AggregatedBar dataclass instances, or None if file missing.
        """
        path = self._dollar_bars_path(asset)
        if not path.exists():
            return None

        from sibyl.domains.crypto.data.bar_aggregators import AggregatedBar

        df = pd.read_parquet(path)
        return [
            AggregatedBar(
                start_ts=float(row["start_ts"]),
                end_ts=float(row["end_ts"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row["volume"]),
                dollar_volume=float(row["dollar_volume"]),
                n_trades=int(row["n_trades"]),
                buy_volume_pct=float(row["buy_volume_pct"]),
            )
            for _, row in df.iterrows()
        ]

    # ── Coin Metrics (on-chain network health) ────────────

    def _coinmetrics_path(self, asset: str, metric: str) -> Path:
        return self._dir / f"coinmetrics_{asset.lower()}_{metric}.parquet"

    def save_coinmetrics(
        self,
        asset: str,
        metric: str,
        points: list[CoinMetricsPoint],
    ) -> int:
        """Save Coin Metrics data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [p.timestamp for p in points],
                "value": [p.value for p in points],
            },
        )
        return self._save_df(self._coinmetrics_path(asset, metric), df)

    def load_coinmetrics(
        self,
        asset: str,
        metric: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load Coin Metrics data. Columns: timestamp, value."""
        return self._load_df(
            self._coinmetrics_path(asset, metric),
            ["timestamp", "value"],
            start,
            end,
        )

    # ── CryptoQuant (exchange flows) ─────────────────────

    def _exchange_flow_path(self, asset: str, metric: str) -> Path:
        return self._dir / f"exchange_flow_{asset.lower()}_{metric}.parquet"

    def save_exchange_flow(
        self,
        asset: str,
        metric: str,
        points: list[ExchangeFlowPoint],
    ) -> int:
        """Save exchange flow data to parquet, returns total rows."""
        if not points:
            return 0
        df = pd.DataFrame(
            {
                "timestamp": [p.timestamp for p in points],
                "value": [p.value for p in points],
            },
        )
        return self._save_df(self._exchange_flow_path(asset, metric), df)

    def load_exchange_flow(
        self,
        asset: str,
        metric: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> pd.DataFrame:
        """Load exchange flow data. Columns: timestamp, value."""
        return self._load_df(
            self._exchange_flow_path(asset, metric),
            ["timestamp", "value"],
            start,
            end,
        )
