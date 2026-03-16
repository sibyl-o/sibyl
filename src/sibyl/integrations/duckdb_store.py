"""DuckDB query engine for analytics over parquet files.

Provides fast analytical queries with predicate pushdown on crypto parquet data.
Falls back gracefully when DuckDB is not installed (pandas-based queries continue
to work via CryptoDataStore).

Key capabilities:
    - Predicate pushdown on parquet reads (only scan needed rows)
    - SQL LEAD() window for batch label generation
    - Time-synchronized cross-asset joins
    - Point-in-time queries for feature extraction

Usage:
    from sibyl.integrations.duckdb_store import DuckDBQueryEngine

    engine = DuckDBQueryEngine("data/crypto")
    df = engine.query_prices("BTC", "1d", start="2023-01-01")
    labels = engine.generate_labels_batch("BTC", "1d", [0.95, 1.05], [3, 7], 90)
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_]+$")


class DuckDBQueryEngine:
    """Analytical query engine over parquet files using DuckDB.

    Supports use as a context manager::

        with DuckDBQueryEngine("data/crypto") as engine:
            df = engine.query_prices("BTC", "1d")
    """

    def __init__(self, data_dir: str | Path = "data/crypto") -> None:
        import duckdb

        self._dir = Path(data_dir)
        self._conn = duckdb.connect(":memory:")
        self._closed = False

    # -- context manager ------------------------------------------------

    def __enter__(self) -> DuckDBQueryEngine:
        return self

    def __exit__(self, exc_type: type | None, exc_val: BaseException | None, exc_tb: Any) -> None:
        self.close()

    def __del__(self) -> None:
        """Safety net: close connection if not already closed."""
        if not getattr(self, "_closed", True):
            try:
                self.close()
            except Exception:
                pass

    @property
    def closed(self) -> bool:
        """Whether the underlying DuckDB connection has been closed."""
        return self._closed

    def close(self) -> None:
        """Close the DuckDB connection."""
        if not self._closed:
            self._conn.close()
            self._closed = True

    @staticmethod
    def _validate_identifier(value: str, name: str) -> str:
        """Validate that a string identifier contains only safe characters.

        Prevents SQL injection via file path construction. Allows only
        alphanumeric characters and underscores (e.g. "BTC", "ETH", "1d", "1h",
        "fear_greed").

        Args:
            value: The identifier to validate.
            name: Parameter name for error messages.

        Returns:
            The validated string.

        Raises:
            ValueError: If the identifier contains unsafe characters.
        """
        if not isinstance(value, str) or not _SAFE_IDENTIFIER_RE.match(value):
            raise ValueError(
                f"Invalid {name}: {value!r}. "
                f"Only alphanumeric characters and underscores are allowed."
            )
        return value

    def _parquet_path(self, asset: str, interval: str) -> str:
        self._validate_identifier(asset, "asset")
        self._validate_identifier(interval, "interval")
        return str(self._dir / f"{asset.upper()}_{interval}.parquet")

    def _supplementary_path(self, table_type: str, identifier: str) -> str:
        """Build path for supplementary parquet files."""
        self._validate_identifier(table_type, "table_type")
        self._validate_identifier(identifier, "identifier")
        name_map = {
            "funding": f"{identifier.upper()}_funding.parquet",
            "oi": f"{identifier.upper()}_oi.parquet",
            "iv": f"{identifier.upper()}_iv.parquet",
            "macro": f"macro_{identifier}.parquet",
            "fear_greed": "fear_greed.parquet",
        }
        filename = name_map.get(table_type, f"{table_type}_{identifier}.parquet")
        return str(self._dir / filename)

    def query_prices(
        self,
        asset: str,
        interval: str,
        start: str | datetime | None = None,
        end: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Query OHLCV prices with predicate pushdown.

        Args:
            asset: "BTC" or "ETH"
            interval: Candle interval ("1d", "1h", etc.)
            start: Start timestamp filter (inclusive)
            end: End timestamp filter (inclusive)

        Returns:
            DataFrame with columns: timestamp, open, high, low, close, volume
        """
        path = self._parquet_path(asset, interval)
        if not Path(path).exists():
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

        conditions = []
        params: list[Any] = []
        if start is not None:
            conditions.append("timestamp >= ?")
            params.append(start)
        if end is not None:
            conditions.append("timestamp <= ?")
            params.append(end)

        where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
        query = f"SELECT * FROM read_parquet('{path}'){where} ORDER BY timestamp"

        return self._conn.execute(query, params).fetchdf()

    def query_prices_at(
        self,
        asset: str,
        interval: str,
        as_of: str | datetime,
        lookback_bars: int = 90,
    ) -> pd.DataFrame:
        """Point-in-time query: return last N bars up to as_of.

        Args:
            asset: "BTC" or "ETH"
            interval: Candle interval
            as_of: Point in time (inclusive upper bound)
            lookback_bars: Number of bars to return

        Returns:
            DataFrame sorted by timestamp ascending (last N bars)
        """
        path = self._parquet_path(asset, interval)
        if not Path(path).exists():
            return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])

        query = f"""
        SELECT * FROM (
            SELECT *, ROW_NUMBER() OVER (ORDER BY timestamp DESC) AS rn
            FROM read_parquet('{path}')
            WHERE timestamp <= ?
        ) t
        WHERE rn <= ?
        ORDER BY timestamp
        """
        return self._conn.execute(query, [as_of, lookback_bars]).fetchdf()

    def generate_labels_batch(
        self,
        asset: str,
        interval: str,
        strike_pcts: list[float],
        expiry_days: list[int],
        start_idx: int = 90,
    ) -> pd.DataFrame:
        """Generate training labels using SQL LEAD() window.

        For each row (from start_idx onward), for each strike_pct and expiry_days,
        computes: label = 1 if close[i+expiry_days] > close[i] * strike_pct else 0.

        This replaces the O(N × S × E) Python loop with a single SQL query.

        Args:
            asset: "BTC" or "ETH"
            interval: Candle interval
            strike_pcts: Strike percentages of current price
            expiry_days: List of expiry horizons in bars
            start_idx: Skip first N bars (need history for features)

        Returns:
            DataFrame with columns: idx, timestamp, close, strike_pct,
            expiry_days, future_close, label
        """
        path = self._parquet_path(asset, interval)
        if not Path(path).exists():
            return pd.DataFrame()

        # Validate numeric inputs that get interpolated into SQL
        if not isinstance(start_idx, int) or start_idx < 0:
            raise ValueError(f"start_idx must be a non-negative integer, got {start_idx!r}")
        for d in expiry_days:
            if not isinstance(d, int) or d < 1:
                raise ValueError(f"expiry_days values must be positive integers, got {d!r}")
        for p in strike_pcts:
            if not isinstance(p, (int, float)):
                raise ValueError(f"strike_pcts values must be numeric, got {p!r}")

        # Build UNION of all strike/expiry combos using LEAD()
        lead_cols = []
        for days in set(expiry_days):
            lead_cols.append(f"LEAD(close, {days}) OVER (ORDER BY timestamp) AS future_{days}d")

        leads = ", ".join(lead_cols)
        query = f"""
        WITH base AS (
            SELECT
                ROW_NUMBER() OVER (ORDER BY timestamp) - 1 AS idx,
                timestamp,
                close,
                {leads}
            FROM read_parquet('{path}')
        )
        SELECT
            b.idx, b.timestamp, b.close,
            s.strike_pct, s.expiry_days,
            CASE s.expiry_days
        """

        # Build CASE for each expiry to select the right LEAD column
        for days in set(expiry_days):
            query += f"        WHEN {days} THEN b.future_{days}d\n"

        query += """    END AS future_close,
        CASE WHEN (
            CASE s.expiry_days
        """
        for days in set(expiry_days):
            query += f"        WHEN {days} THEN b.future_{days}d\n"

        query += """    END) > b.close * s.strike_pct THEN 1 ELSE 0 END AS label
        FROM base b
        CROSS JOIN (
            VALUES
        """

        # Generate VALUES rows for all strike/expiry combos
        value_rows = []
        for pct in strike_pcts:
            for days in expiry_days:
                value_rows.append(f"({pct}, {days})")

        query += "        " + ", ".join(value_rows)
        query += f"""
        ) AS s(strike_pct, expiry_days)
        WHERE b.idx >= {start_idx}
          AND b.close > 0
          AND (CASE s.expiry_days
        """
        for days in set(expiry_days):
            query += f"        WHEN {days} THEN b.future_{days}d\n"

        query += """    END) IS NOT NULL
        ORDER BY b.idx, s.strike_pct, s.expiry_days
        """

        return self._conn.execute(query).fetchdf()

    def cross_asset_join(
        self,
        asset_a: str,
        asset_b: str,
        interval: str,
        as_of: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Time-synchronized join of two asset price series.

        Args:
            asset_a: First asset
            asset_b: Second asset
            interval: Candle interval
            as_of: Optional upper bound on timestamps

        Returns:
            DataFrame with columns: timestamp, {a}_close, {b}_close, etc.
        """
        path_a = self._parquet_path(asset_a, interval)
        path_b = self._parquet_path(asset_b, interval)

        if not Path(path_a).exists() or not Path(path_b).exists():
            return pd.DataFrame()

        a = asset_a.lower()
        b = asset_b.lower()

        params: list[Any] = []
        where = ""
        if as_of is not None:
            where = "WHERE a.timestamp <= ?"
            params.append(as_of)

        query = f"""
        SELECT
            a.timestamp,
            a.close AS {a}_close,
            a.volume AS {a}_volume,
            b.close AS {b}_close,
            b.volume AS {b}_volume
        FROM read_parquet('{path_a}') a
        JOIN read_parquet('{path_b}') b
            ON a.timestamp = b.timestamp
        {where}
        ORDER BY a.timestamp
        """
        return self._conn.execute(query, params).fetchdf()

    def query_supplementary(
        self,
        table_type: str,
        identifier: str,
        end: str | datetime | None = None,
    ) -> pd.DataFrame:
        """Query supplementary data (funding, OI, IV, macro).

        Args:
            table_type: "funding", "oi", "iv", "macro", "fear_greed"
            identifier: Asset name or series ID
            end: Optional upper bound on timestamps

        Returns:
            DataFrame with the supplementary data
        """
        path = self._supplementary_path(table_type, identifier)
        if not Path(path).exists():
            return pd.DataFrame()

        params: list[Any] = []
        where = ""
        if end is not None:
            where = " WHERE timestamp <= ?"
            params.append(end)
        query = f"SELECT * FROM read_parquet('{path}'){where} ORDER BY timestamp"
        return self._conn.execute(query, params).fetchdf()

    def row_count(self, asset: str, interval: str) -> int:
        """Count rows in a parquet file without loading it."""
        path = self._parquet_path(asset, interval)
        if not Path(path).exists():
            return 0
        result = self._conn.execute(f"SELECT COUNT(*) FROM read_parquet('{path}')").fetchone()
        return result[0] if result else 0
