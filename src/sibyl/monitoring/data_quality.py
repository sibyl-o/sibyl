"""Data quality monitoring for parquet data sources.

Checks staleness, completeness, anomaly counts, and NaN ratios for
parquet files used by the Sibyl trading pipeline.  Designed to run as a
periodic health check (e.g. via ``sibyl monitor`` CLI or cron) so that
stale or degraded data is caught before it affects trading decisions.

Usage::

    from sibyl.monitoring.data_quality import DataQualityConfig, DataQualityMonitor

    monitor = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
    report = monitor.check_parquet(Path("data/crypto/BTC_1h.parquet"))
    print(report.is_healthy, report.issues)

    reports = monitor.check_all(Path("data/crypto/"))
    print(monitor.summary(reports))
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class DataQualityConfig:
    """Thresholds for data quality checks."""

    max_staleness_hours: float = 4.0
    min_completeness: float = 0.95
    anomaly_zscore: float = 4.0
    min_rows: int = 100
    nan_ratio_threshold: float = 0.05

    def __post_init__(self) -> None:
        if self.max_staleness_hours < 0:
            raise ValueError(f"max_staleness_hours must be >= 0, got {self.max_staleness_hours}")
        if not 0.0 <= self.min_completeness <= 1.0:
            raise ValueError(f"min_completeness must be in [0, 1], got {self.min_completeness}")
        if self.anomaly_zscore <= 0:
            raise ValueError(f"anomaly_zscore must be > 0, got {self.anomaly_zscore}")
        if self.min_rows < 0:
            raise ValueError(f"min_rows must be >= 0, got {self.min_rows}")
        if not 0.0 <= self.nan_ratio_threshold <= 1.0:
            raise ValueError(
                f"nan_ratio_threshold must be in [0, 1], got {self.nan_ratio_threshold}"
            )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QualityReport:
    """Immutable result of a single parquet quality check."""

    source: str
    checked_at: float  # epoch seconds
    staleness_hours: float
    completeness: float  # 0.0-1.0
    nan_ratio: float
    anomaly_count: int
    row_count: int
    is_healthy: bool
    issues: tuple[str, ...]  # frozen → tuple not list
    exchange_source_mismatch: bool = False


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class DataQualityMonitor:
    """Check parquet data files for staleness, gaps, anomalies, and NaN pollution."""

    def __init__(
        self,
        config: DataQualityConfig | None = None,
        alert_manager: Any | None = None,
    ) -> None:
        self._config = config or DataQualityConfig()
        self._alert_manager = alert_manager

    # ---- single file -------------------------------------------------------

    def check_parquet(self, path: Path, *, expected_freq: str = "1h") -> QualityReport:
        """Run all quality checks on a single parquet file.

        Parameters
        ----------
        path:
            Path to a ``.parquet`` file.
        expected_freq:
            Expected bar frequency (pandas offset alias, e.g. ``"1h"``,
            ``"4h"``, ``"1d"``).  Used to compute completeness.
        """
        cfg = self._config
        df = pd.read_parquet(path)
        row_count = len(df)
        checked_at = time.time()
        issues: list[str] = []

        # -- staleness -------------------------------------------------------
        staleness_hours = self._compute_staleness(df, path, now=checked_at)

        # -- completeness ----------------------------------------------------
        completeness = self._compute_completeness(df, expected_freq)

        # -- NaN ratio -------------------------------------------------------
        nan_ratio = self._compute_nan_ratio(df)

        # -- anomalies -------------------------------------------------------
        anomaly_count = self._count_anomalies(df, cfg.anomaly_zscore)

        if anomaly_count > 0 and self._alert_manager is not None:
            from sibyl.monitoring.alert_manager import AlertLevel

            self._alert_manager.alert(
                AlertLevel.WARNING,
                "Data Anomaly",
                f"{path.name} outlier: {anomaly_count} values exceed {cfg.anomaly_zscore}x z-score",
            )

        # -- threshold checks ------------------------------------------------
        if staleness_hours > cfg.max_staleness_hours:
            issues.append(
                f"Stale: {staleness_hours:.1f}h > {cfg.max_staleness_hours:.1f}h threshold"
            )
            if self._alert_manager is not None:
                from sibyl.monitoring.alert_manager import AlertLevel

                self._alert_manager.alert(
                    AlertLevel.WARNING,
                    "Data Stale",
                    f"{path.name} data is {staleness_hours:.1f}h old",
                )

        if completeness < cfg.min_completeness:
            issues.append(
                f"Low completeness: {completeness:.2%} < {cfg.min_completeness:.2%} threshold"
            )

        if nan_ratio > cfg.nan_ratio_threshold:
            issues.append(
                f"High NaN ratio: {nan_ratio:.2%} > {cfg.nan_ratio_threshold:.2%} threshold"
            )
            if self._alert_manager is not None:
                from sibyl.monitoring.alert_manager import AlertLevel

                self._alert_manager.alert(
                    AlertLevel.WARNING,
                    "Data Quality",
                    f"{path.name} has {nan_ratio:.0%} NaN",
                )

        if row_count < cfg.min_rows:
            issues.append(f"Too few rows: {row_count} < {cfg.min_rows} minimum")

        # -- exchange source mismatch -----------------------------------------
        exchange_mismatch = self.flag_exchange_mismatch(df)

        is_healthy = len(issues) == 0

        return QualityReport(
            source=path.name,
            checked_at=checked_at,
            staleness_hours=staleness_hours,
            completeness=completeness,
            nan_ratio=nan_ratio,
            anomaly_count=anomaly_count,
            row_count=row_count,
            is_healthy=is_healthy,
            issues=tuple(issues),
            exchange_source_mismatch=exchange_mismatch,
        )

    # ---- directory scan ----------------------------------------------------

    def check_all(
        self,
        data_dir: Path,
        *,
        freq_map: dict[str, str] | None = None,
    ) -> list[QualityReport]:
        """Check all parquet files under *data_dir* (recursive).

        Parameters
        ----------
        data_dir:
            Root directory to scan.
        freq_map:
            Optional mapping from file stem (e.g. ``"BTC_1h"``) to expected
            frequency (e.g. ``"1h"``).  Files not in the map default to
            ``"1h"``.

        Returns
        -------
        list[QualityReport]
            Sorted with unhealthy files first.
        """
        freq_map = freq_map or {}
        reports: list[QualityReport] = []

        for pq in sorted(data_dir.rglob("*.parquet")):
            freq = freq_map.get(pq.stem, "1h")
            try:
                report = self.check_parquet(pq, expected_freq=freq)
                reports.append(report)
            except Exception:
                logger.exception("Failed to check %s", pq)

        # Sort: unhealthy first (False < True, so ascending puts False first)
        reports.sort(key=lambda r: r.is_healthy)
        return reports

    # ---- summary -----------------------------------------------------------

    def summary(self, reports: list[QualityReport]) -> dict[str, Any]:
        """Aggregate quality reports into a summary dict."""
        if not reports:
            return {
                "total": 0,
                "healthy": 0,
                "unhealthy": 0,
                "worst_staleness_hours": 0.0,
                "worst_completeness": 1.0,
            }

        healthy = sum(1 for r in reports if r.is_healthy)
        return {
            "total": len(reports),
            "healthy": healthy,
            "unhealthy": len(reports) - healthy,
            "worst_staleness_hours": max(r.staleness_hours for r in reports),
            "worst_completeness": min(r.completeness for r in reports),
        }

    # ---- event impact quality ------------------------------------------------

    @staticmethod
    def check_event_impact_quality(
        tracker: Any,
        *,
        min_events: int = 10,
        min_completeness: float = 0.80,
    ) -> dict[str, Any]:
        """Check quality of an EventImpactTracker's data.

        Parameters
        ----------
        tracker : EventImpactTracker
            The tracker instance to audit.
        min_events : int
            Minimum number of events required for a healthy rating.
        min_completeness : float
            Minimum fraction of events with all horizons filled.

        Returns
        -------
        dict with keys: is_healthy, n_events, n_complete, completeness,
        n_pending, issues.
        """
        summary = tracker.compute_summary()
        issues: list[str] = []

        if summary.n_events < min_events:
            issues.append(
                f"Too few events: {summary.n_events} < {min_events} minimum"
            )

        completeness = (
            summary.n_complete / summary.n_events
            if summary.n_events > 0
            else 0.0
        )
        if summary.n_events >= min_events and completeness < min_completeness:
            issues.append(
                f"Low completeness: {completeness:.1%} < {min_completeness:.1%} threshold"
            )

        return {
            "is_healthy": len(issues) == 0,
            "n_events": summary.n_events,
            "n_complete": summary.n_complete,
            "completeness": completeness,
            "n_pending": tracker.n_pending,
            "issues": issues,
        }

    # ---- exchange mismatch ------------------------------------------------

    @staticmethod
    def flag_exchange_mismatch(
        df: pd.DataFrame,
        expected_exchange: str | None = None,
        exchange_col: str = "exchange",
    ) -> bool:
        """Flag if data contains rows from multiple or unexpected exchanges.

        Returns True if:
          - The exchange column contains more than one distinct value, OR
          - An expected_exchange is given and any rows don't match it.

        Returns False if:
          - The exchange column doesn't exist in the DataFrame.
          - All exchange values are consistent (or match expected).
        """
        if exchange_col not in df.columns:
            return False

        unique = df[exchange_col].dropna().unique()
        if len(unique) <= 1 and expected_exchange is None:
            return False

        if expected_exchange is not None:
            return bool((df[exchange_col].dropna() != expected_exchange).any())

        return len(unique) > 1

    # ---- internal ----------------------------------------------------------

    @staticmethod
    def _find_datetime_column(df: pd.DataFrame) -> str | None:
        """Return the first datetime-like column name, or None."""
        for col in df.columns:
            if pd.api.types.is_datetime64_any_dtype(df[col]):
                return str(col)
        return None

    def _compute_staleness(
        self,
        df: pd.DataFrame,
        path: Path,
        *,
        now: float,
    ) -> float:
        """Hours since the most recent timestamp (or file mtime).

        Clamps to zero if the newest timestamp is in the future (clock skew
        or timezone bugs) and logs a warning.
        """
        ts_col = self._find_datetime_column(df)

        if ts_col is not None and len(df) > 0:
            max_ts = df[ts_col].max()
            if pd.notna(max_ts):
                # Convert to epoch seconds
                epoch = pd.Timestamp(max_ts).timestamp()
                staleness = (now - epoch) / 3600.0
                if staleness < 0:
                    logger.warning(
                        "Future timestamp in %s: max_ts=%s is %.1fh ahead of now",
                        path.name,
                        max_ts,
                        abs(staleness),
                    )
                    return 0.0
                return float(staleness)

        # Fallback: file modification time
        mtime = path.stat().st_mtime
        return max((now - mtime) / 3600.0, 0.0)

    @staticmethod
    def _compute_completeness(df: pd.DataFrame, expected_freq: str) -> float:
        """Fraction of expected bars that are present."""
        ts_col = DataQualityMonitor._find_datetime_column(df)
        if ts_col is None or len(df) <= 1:
            return 1.0

        min_ts = df[ts_col].min()
        max_ts = df[ts_col].max()
        if pd.isna(min_ts) or pd.isna(max_ts) or min_ts == max_ts:
            return 1.0

        expected = pd.date_range(start=min_ts, end=max_ts, freq=expected_freq)
        if len(expected) == 0:
            return 1.0

        completeness = len(df) / len(expected)
        return min(completeness, 1.0)

    @staticmethod
    def _compute_nan_ratio(df: pd.DataFrame) -> float:
        """Fraction of NaN cells across all numeric columns."""
        numeric = df.select_dtypes(include=[np.number])
        if numeric.size == 0:
            return 0.0
        return float(numeric.isna().sum().sum() / numeric.size)

    @staticmethod
    def _count_anomalies(df: pd.DataFrame, zscore_threshold: float) -> int:
        """Count values exceeding the Z-score threshold across numeric columns."""
        numeric = df.select_dtypes(include=[np.number])
        if numeric.empty:
            return 0

        count = 0
        for col in numeric.columns:
            series = numeric[col].dropna()
            if len(series) < 2:
                continue
            mean = series.mean()
            std = series.std()
            if std == 0.0:
                continue
            zscores = ((series - mean) / std).abs()
            count += int((zscores > zscore_threshold).sum())

        return count
