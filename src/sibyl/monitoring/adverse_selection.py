"""Adverse selection cost measurement.

Measures how much the mid-price moves against our position after each fill.
High adverse selection -> we're trading against informed traders who push
the price against us shortly after our fill.

Adverse selection conventions:
    - YES buy at price P: if mid goes DOWN afterwards, that's adverse.
      adverse = fill_price - mid_after  (positive = adverse)
    - NO buy (sell YES) at price P: if mid goes UP afterwards, that's adverse.
      adverse = mid_after - fill_price  (positive = adverse)

In both cases, positive values mean the market moved against us.

Usage::

    analyzer = AdverseSelectionAnalyzer(log_dir="logs/trading")
    df = analyzer.analyze(lookback_minutes=[5, 15, 60])
    result = analyzer.summary()

    # Or from raw DataFrames (no DuckDB required):
    analyzer = AdverseSelectionAnalyzer.from_dataframes(fills_df, snapshots_df)
    result = analyzer.summary()

CLI::

    sibyl monitor adverse-selection --log-dir logs/trading
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

# Default lookback horizons in minutes
DEFAULT_HORIZONS = [5, 15, 60]

# Default threshold for "severe" adverse selection (in cents)
DEFAULT_SEVERITY_THRESHOLD = 3.0


@dataclass(frozen=True, slots=True)
class AdverseSelectionResult:
    """Result of adverse selection analysis.

    Attributes:
        n_fills: Number of fills analyzed.
        mean_adverse_5m: Mean adverse selection at 5-minute horizon (cents).
        mean_adverse_15m: Mean adverse selection at 15-minute horizon (cents).
        mean_adverse_60m: Mean adverse selection at 60-minute horizon (cents).
        worst_horizon: The horizon with the highest mean adverse selection.
        is_severe: True if the worst horizon's mean exceeds the threshold.
    """

    n_fills: int
    mean_adverse_5m: float
    mean_adverse_15m: float
    mean_adverse_60m: float
    worst_horizon: str
    is_severe: bool


class AdverseSelectionAnalyzer:
    """Analyze post-fill price movement to quantify adverse selection.

    Supports two modes:
    1. Log-based: reads fills and snapshots from JSONL trade logs via DuckDB.
    2. DataFrame-based: accepts pre-built DataFrames (for testing / embedding).
    """

    def __init__(
        self,
        log_dir: str = "logs/trading",
        severity_threshold: float = DEFAULT_SEVERITY_THRESHOLD,
    ) -> None:
        self._log_dir = log_dir
        self._severity_threshold = severity_threshold
        # Optional pre-loaded DataFrames (set via from_dataframes)
        self._fills_df: pd.DataFrame | None = None
        self._snapshots_df: pd.DataFrame | None = None
        # Cache last analysis result
        self._last_result: AdverseSelectionResult | None = None
        self._last_detail_df: pd.DataFrame | None = None

    @classmethod
    def from_dataframes(
        cls,
        fills_df: pd.DataFrame,
        snapshots_df: pd.DataFrame,
        severity_threshold: float = DEFAULT_SEVERITY_THRESHOLD,
    ) -> AdverseSelectionAnalyzer:
        """Create an analyzer from pre-built DataFrames.

        Args:
            fills_df: DataFrame with columns: timestamp, contract_id, side,
                price_cents, quantity.
            snapshots_df: DataFrame with columns: timestamp, contract_id,
                mid_cents.
            severity_threshold: Threshold for severe adverse selection (cents).
        """
        obj = cls(severity_threshold=severity_threshold)
        obj._fills_df = fills_df
        obj._snapshots_df = snapshots_df
        return obj

    def _get_engine(self) -> Any:
        """Lazy-load LogQueryEngine (requires duckdb)."""
        from sibyl.monitoring.log_query import LogQueryEngine

        return LogQueryEngine(self._log_dir)

    def _load_fills(self) -> pd.DataFrame:
        """Get fills from pre-loaded DataFrame or DuckDB."""
        if self._fills_df is not None:
            return self._fills_df
        try:
            engine = self._get_engine()
            return engine.fills()
        except (ImportError, Exception) as exc:
            logger.warning("Cannot load fills: %s", exc)
            return pd.DataFrame()

    def _load_snapshots(self) -> pd.DataFrame:
        """Get equity/mid-price snapshots from pre-loaded DataFrame or DuckDB."""
        if self._snapshots_df is not None:
            return self._snapshots_df
        # DuckDB path: query equity_snapshot events from JSONL logs
        try:
            engine = self._get_engine()
            sql = """
                SELECT
                    timestamp,
                    json_extract_string(data, '$.contract_id') AS contract_id,
                    CAST(json_extract(data, '$.mid_cents') AS DOUBLE) AS mid_cents
                FROM logs
                WHERE event = 'equity_snapshot'
                ORDER BY timestamp ASC
            """
            return engine.query(sql)
        except (ImportError, Exception) as exc:
            logger.warning("Cannot load snapshots: %s", exc)
            return pd.DataFrame()

    def analyze(
        self,
        lookback_minutes: list[int] | None = None,
    ) -> pd.DataFrame:
        """Compute per-fill adverse selection at given lookback horizons.

        For each fill, find the nearest mid-price snapshot after each
        lookback period and compute the price movement against us.

        Adverse selection (positive = market moved against our fill):
            YES buy:  adverse = fill_price - mid_after
            NO buy:   adverse = mid_after - fill_price

        Returns:
            DataFrame with fill details and adverse_Xm columns for each
            horizon.  Empty DataFrame if no fills or snapshots available.
        """
        if lookback_minutes is None:
            lookback_minutes = list(DEFAULT_HORIZONS)

        fills_df = self._load_fills()
        if fills_df.empty:
            self._last_detail_df = pd.DataFrame()
            return pd.DataFrame()

        snapshots_df = self._load_snapshots()

        # Ensure timestamp columns are datetime
        fills_df = fills_df.copy()
        fills_df["timestamp"] = pd.to_datetime(fills_df["timestamp"])

        result_rows: list[dict] = []

        if snapshots_df.empty:
            # No snapshots: return fills with NaN adverse columns
            for _, fill in fills_df.iterrows():
                row: dict[str, Any] = {
                    "timestamp": fill["timestamp"],
                    "contract_id": fill.get("contract_id", ""),
                    "side": fill.get("side", ""),
                    "price_cents": fill.get("price_cents", 0),
                    "quantity": fill.get("quantity", 0),
                }
                for h in lookback_minutes:
                    row[f"adverse_{h}m"] = float("nan")
                result_rows.append(row)
            df = pd.DataFrame(result_rows)
            self._last_detail_df = df
            return df

        snapshots_df = snapshots_df.copy()
        snapshots_df["timestamp"] = pd.to_datetime(snapshots_df["timestamp"])

        for _, fill in fills_df.iterrows():
            fill_time = fill["timestamp"]
            contract_id = fill.get("contract_id", "")
            side = str(fill.get("side", "")).lower()
            fill_price = float(fill.get("price_cents", 0))

            row = {
                "timestamp": fill_time,
                "contract_id": contract_id,
                "side": side,
                "price_cents": fill_price,
                "quantity": fill.get("quantity", 0),
            }

            # Filter snapshots for the same contract
            contract_snaps = snapshots_df
            if contract_id and "contract_id" in snapshots_df.columns:
                contract_snaps = snapshots_df[snapshots_df["contract_id"] == contract_id]

            for h in lookback_minutes:
                target_time = fill_time + timedelta(minutes=h)
                adverse = self._compute_adverse_at_horizon(
                    fill_price,
                    side,
                    target_time,
                    contract_snaps,
                )
                row[f"adverse_{h}m"] = adverse

            result_rows.append(row)

        df = pd.DataFrame(result_rows)
        self._last_detail_df = df
        return df

    @staticmethod
    def _compute_adverse_at_horizon(
        fill_price: float,
        side: str,
        target_time: Any,
        snapshots: pd.DataFrame,
    ) -> float:
        """Find the closest snapshot to target_time and compute adverse selection.

        Returns:
            Adverse selection in cents (positive = market moved against us).
            NaN if no snapshots available.
        """
        if snapshots.empty or "mid_cents" not in snapshots.columns:
            return float("nan")

        # Find snapshot closest to target_time
        diffs = (snapshots["timestamp"] - target_time).abs()
        idx = diffs.idxmin()
        mid_after = float(snapshots.loc[idx, "mid_cents"])

        # Compute adverse selection:
        # YES buy: overpaid if mid drops → adverse = fill_price - mid_after
        # NO buy (sell YES): underpaid if mid rises → adverse = mid_after - fill_price
        if side in ("yes", "buy"):
            return fill_price - mid_after
        else:
            return mid_after - fill_price

    def summary(self) -> dict[str, Any]:
        """Aggregate adverse selection statistics.

        Runs analyze() if not already cached, then returns a dict
        with n_fills, mean_adverse_5m, mean_adverse_15m, mean_adverse_60m,
        worst_horizon, and is_severe.

        Returns:
            Dict with aggregate stats.  Missing horizons default to 0.0.
        """
        # Run analysis if needed
        if self._last_detail_df is None:
            self.analyze()

        df = self._last_detail_df
        if df is None or df.empty:
            return {
                "n_fills": 0,
                "mean_adverse_5m": 0.0,
                "mean_adverse_15m": 0.0,
                "mean_adverse_60m": 0.0,
                "worst_horizon": "5m",
                "is_severe": False,
            }

        n_fills = len(df)
        means: dict[str, float] = {}
        for h in DEFAULT_HORIZONS:
            col = f"adverse_{h}m"
            if col in df.columns:
                vals = df[col].dropna()
                means[f"{h}m"] = float(vals.mean()) if len(vals) > 0 else 0.0
            else:
                means[f"{h}m"] = 0.0

        # Determine worst horizon
        worst_key = max(means, key=lambda k: means[k])
        worst_val = means[worst_key]

        return {
            "n_fills": n_fills,
            "mean_adverse_5m": means["5m"],
            "mean_adverse_15m": means["15m"],
            "mean_adverse_60m": means["60m"],
            "worst_horizon": worst_key,
            "is_severe": worst_val > self._severity_threshold,
        }

    def get_result(self) -> AdverseSelectionResult:
        """Return a frozen AdverseSelectionResult from the last analysis.

        Runs analyze() if not already cached.
        """
        stats = self.summary()
        return AdverseSelectionResult(
            n_fills=int(stats["n_fills"]),
            mean_adverse_5m=stats["mean_adverse_5m"],
            mean_adverse_15m=stats["mean_adverse_15m"],
            mean_adverse_60m=stats["mean_adverse_60m"],
            worst_horizon=str(stats["worst_horizon"]),
            is_severe=bool(stats["is_severe"]),
        )

    def reset(self) -> None:
        """Clear cached analysis results."""
        self._last_result = None
        self._last_detail_df = None
