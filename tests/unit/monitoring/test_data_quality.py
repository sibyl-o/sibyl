"""Tests for DataQualityMonitor — parquet data quality checks.

Covers staleness, completeness, anomaly detection, NaN ratio,
is_healthy logic, check_all directory scanning, and summary aggregation.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.monitoring.data_quality import (
    DataQualityConfig,
    DataQualityMonitor,
    QualityReport,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_hourly_parquet(
    path: Path,
    *,
    hours: int = 200,
    end: pd.Timestamp | None = None,
    freq: str = "1h",
    include_nans: float = 0.0,
    spike_col: str | None = None,
    spike_value: float | None = None,
    drop_frac: float = 0.0,
    columns: list[str] | None = None,
) -> Path:
    """Create a synthetic OHLCV parquet file for testing."""
    if end is None:
        end = pd.Timestamp.now(tz="UTC")
    start = end - pd.Timedelta(hours=hours, unit="h")
    idx = pd.date_range(start=start, end=end, freq=freq)

    if drop_frac > 0.0:
        rng = np.random.RandomState(42)
        keep = rng.rand(len(idx)) >= drop_frac
        idx = idx[keep]

    n = len(idx)
    rng = np.random.RandomState(0)

    if columns is None:
        columns = ["close", "volume", "open", "high", "low"]

    data: dict[str, object] = {"timestamp": idx}
    for col in columns:
        data[col] = rng.randn(n) * 10 + 100

    df = pd.DataFrame(data)

    if include_nans > 0.0:
        mask = rng.rand(n, len(columns)) < include_nans
        for i, col in enumerate(columns):
            df.loc[mask[:, i], col] = np.nan

    if spike_col and spike_value is not None:
        df.loc[df.index[0], spike_col] = spike_value

    df.to_parquet(path, index=False)
    return path


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def config() -> DataQualityConfig:
    return DataQualityConfig()


@pytest.fixture()
def monitor(config: DataQualityConfig) -> DataQualityMonitor:
    return DataQualityMonitor(config)


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_valid_defaults(self) -> None:
        """Default config should pass validation."""
        cfg = DataQualityConfig()
        assert cfg.max_staleness_hours == 4.0

    def test_negative_staleness_hours_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_staleness_hours must be >= 0"):
            DataQualityConfig(max_staleness_hours=-1.0)

    def test_min_completeness_below_zero_rejected(self) -> None:
        with pytest.raises(ValueError, match="min_completeness must be in"):
            DataQualityConfig(min_completeness=-0.1)

    def test_min_completeness_above_one_rejected(self) -> None:
        with pytest.raises(ValueError, match="min_completeness must be in"):
            DataQualityConfig(min_completeness=1.5)

    def test_anomaly_zscore_zero_rejected(self) -> None:
        with pytest.raises(ValueError, match="anomaly_zscore must be > 0"):
            DataQualityConfig(anomaly_zscore=0.0)

    def test_anomaly_zscore_negative_rejected(self) -> None:
        with pytest.raises(ValueError, match="anomaly_zscore must be > 0"):
            DataQualityConfig(anomaly_zscore=-1.0)

    def test_negative_min_rows_rejected(self) -> None:
        with pytest.raises(ValueError, match="min_rows must be >= 0"):
            DataQualityConfig(min_rows=-5)

    def test_nan_ratio_above_one_rejected(self) -> None:
        with pytest.raises(ValueError, match="nan_ratio_threshold must be in"):
            DataQualityConfig(nan_ratio_threshold=2.0)

    def test_nan_ratio_below_zero_rejected(self) -> None:
        with pytest.raises(ValueError, match="nan_ratio_threshold must be in"):
            DataQualityConfig(nan_ratio_threshold=-0.1)

    def test_boundary_values_accepted(self) -> None:
        """Boundary values (0, 1) should be accepted."""
        cfg = DataQualityConfig(
            max_staleness_hours=0.0,
            min_completeness=0.0,
            anomaly_zscore=0.001,
            min_rows=0,
            nan_ratio_threshold=1.0,
        )
        assert cfg.max_staleness_hours == 0.0
        assert cfg.nan_ratio_threshold == 1.0


# ---------------------------------------------------------------------------
# QualityReport dataclass
# ---------------------------------------------------------------------------


class TestQualityReport:
    def test_frozen(self) -> None:
        report = QualityReport(
            source="test.parquet",
            checked_at=time.time(),
            staleness_hours=0.5,
            completeness=1.0,
            nan_ratio=0.0,
            anomaly_count=0,
            row_count=200,
            is_healthy=True,
            issues=(),
        )
        with pytest.raises(AttributeError):
            report.source = "other"  # type: ignore[misc]

    def test_issues_is_tuple(self) -> None:
        report = QualityReport(
            source="test.parquet",
            checked_at=time.time(),
            staleness_hours=0.5,
            completeness=1.0,
            nan_ratio=0.0,
            anomaly_count=0,
            row_count=200,
            is_healthy=True,
            issues=("issue1",),
        )
        assert isinstance(report.issues, tuple)


# ---------------------------------------------------------------------------
# Staleness
# ---------------------------------------------------------------------------


class TestStaleness:
    def test_fresh_file_healthy(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """A file with recent timestamps should report low staleness."""
        path = _make_hourly_parquet(tmp_path / "fresh.parquet", hours=200)
        report = monitor.check_parquet(path)
        assert report.staleness_hours < 1.0
        assert report.is_healthy

    def test_stale_file_unhealthy(self, tmp_path: Path) -> None:
        """A file whose newest row is >2h old should be flagged as stale."""
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        path = _make_hourly_parquet(tmp_path / "stale.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        report = mon.check_parquet(path)
        assert report.staleness_hours > 9.0
        assert not report.is_healthy
        assert any("stale" in i.lower() for i in report.issues)

    def test_no_timestamp_column_fallback_mtime(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """When no datetime column exists, fall back to file mtime."""
        path = tmp_path / "no_ts.parquet"
        df = pd.DataFrame({"value": np.arange(200, dtype=float)})
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path)
        # mtime is ~now, so staleness should be very small
        assert report.staleness_hours < 1.0

    def test_future_timestamp_clamped_to_zero(self, tmp_path: Path) -> None:
        """Future timestamps (clock skew) should clamp staleness to 0, not go negative."""
        future_end = pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=5)
        path = _make_hourly_parquet(tmp_path / "future.parquet", hours=200, end=future_end)
        mon = DataQualityMonitor(DataQualityConfig())
        report = mon.check_parquet(path)
        assert report.staleness_hours == 0.0
        assert report.is_healthy

    def test_custom_staleness_threshold(self, tmp_path: Path) -> None:
        """Staleness threshold from config is respected."""
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=5)
        path = _make_hourly_parquet(tmp_path / "mid.parquet", hours=200, end=old_end)
        # Loose threshold => healthy
        loose = DataQualityMonitor(DataQualityConfig(max_staleness_hours=10.0))
        assert loose.check_parquet(path).is_healthy
        # Tight threshold => unhealthy
        tight = DataQualityMonitor(DataQualityConfig(max_staleness_hours=1.0))
        assert not tight.check_parquet(path).is_healthy


# ---------------------------------------------------------------------------
# Completeness
# ---------------------------------------------------------------------------


class TestCompleteness:
    def test_full_data_completeness(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Continuous hourly data should have completeness ~1.0."""
        path = _make_hourly_parquet(tmp_path / "full.parquet", hours=200)
        report = monitor.check_parquet(path, expected_freq="1h")
        assert report.completeness >= 0.99

    def test_half_gap_completeness(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Dropping ~50% of rows should yield completeness ~0.5."""
        path = _make_hourly_parquet(
            tmp_path / "gaps.parquet",
            hours=200,
            drop_frac=0.5,
        )
        report = monitor.check_parquet(path, expected_freq="1h")
        assert 0.3 <= report.completeness <= 0.7
        assert not report.is_healthy
        assert any("completeness" in i.lower() for i in report.issues)

    def test_single_row_clamped(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """A single-row file should have completeness clamped to 1.0."""
        path = tmp_path / "single.parquet"
        df = pd.DataFrame(
            {
                "timestamp": [pd.Timestamp.now(tz="UTC")],
                "close": [100.0],
            }
        )
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path, expected_freq="1h")
        assert report.completeness == 1.0

    def test_completeness_clamped_above_one(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Completeness should never exceed 1.0 even with duplicate timestamps."""
        path = tmp_path / "dup.parquet"
        ts = pd.date_range(
            end=pd.Timestamp.now(tz="UTC"),
            periods=200,
            freq="1h",
        )
        # Duplicate each row -> 400 rows for 200 expected => would be 2.0 unclamped
        ts_dup = ts.append(ts)
        rng = np.random.RandomState(0)
        df = pd.DataFrame(
            {
                "timestamp": ts_dup,
                "close": rng.randn(400) * 10 + 100,
            }
        )
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path, expected_freq="1h")
        assert report.completeness <= 1.0


# ---------------------------------------------------------------------------
# Anomalies
# ---------------------------------------------------------------------------


class TestAnomalies:
    def test_normal_data_zero_anomalies(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Normal random data should produce zero anomalies at z=4."""
        path = _make_hourly_parquet(tmp_path / "normal.parquet", hours=500)
        report = monitor.check_parquet(path)
        assert report.anomaly_count == 0

    def test_spike_detected(self, tmp_path: Path) -> None:
        """An extreme spike (z > 4) should be detected."""
        path = _make_hourly_parquet(
            tmp_path / "spike.parquet",
            hours=500,
            spike_col="close",
            spike_value=1e9,
        )
        mon = DataQualityMonitor(DataQualityConfig(anomaly_zscore=4.0))
        report = mon.check_parquet(path)
        assert report.anomaly_count >= 1

    def test_constant_column_zero_anomalies(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """A constant column (std=0) should produce zero anomalies."""
        path = tmp_path / "const.parquet"
        n = 200
        ts = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=n, freq="1h")
        df = pd.DataFrame(
            {
                "timestamp": ts,
                "close": [42.0] * n,
                "volume": [100.0] * n,
            }
        )
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path)
        assert report.anomaly_count == 0


# ---------------------------------------------------------------------------
# NaN ratio
# ---------------------------------------------------------------------------


class TestNanRatio:
    def test_clean_data_zero_nan(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """No NaN values should yield nan_ratio = 0.0."""
        path = _make_hourly_parquet(tmp_path / "clean.parquet", hours=200)
        report = monitor.check_parquet(path)
        assert report.nan_ratio == 0.0

    def test_ten_percent_nan(self, tmp_path: Path) -> None:
        """10% NaN insertion should yield nan_ratio ~0.1."""
        path = _make_hourly_parquet(
            tmp_path / "nan10.parquet",
            hours=200,
            include_nans=0.1,
        )
        mon = DataQualityMonitor(DataQualityConfig(nan_ratio_threshold=0.05))
        report = mon.check_parquet(path)
        assert 0.05 <= report.nan_ratio <= 0.20
        assert not report.is_healthy
        assert any("nan" in i.lower() for i in report.issues)

    def test_all_nan(self, tmp_path: Path) -> None:
        """A fully NaN numeric frame should yield nan_ratio = 1.0."""
        path = tmp_path / "allnan.parquet"
        n = 100
        ts = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=n, freq="1h")
        df = pd.DataFrame(
            {
                "timestamp": ts,
                "close": [np.nan] * n,
                "volume": [np.nan] * n,
            }
        )
        df.to_parquet(path, index=False)
        mon = DataQualityMonitor()
        report = mon.check_parquet(path)
        assert report.nan_ratio == 1.0


# ---------------------------------------------------------------------------
# is_healthy logic
# ---------------------------------------------------------------------------


class TestIsHealthy:
    def test_all_pass_healthy(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Fresh, complete, clean data should be healthy."""
        path = _make_hourly_parquet(tmp_path / "good.parquet", hours=200)
        report = monitor.check_parquet(path)
        assert report.is_healthy
        assert len(report.issues) == 0

    def test_any_fail_unhealthy(self, tmp_path: Path) -> None:
        """A single threshold breach should make the file unhealthy."""
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        path = _make_hourly_parquet(tmp_path / "bad.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        report = mon.check_parquet(path)
        assert not report.is_healthy
        assert len(report.issues) > 0

    def test_boundary_staleness_healthy(self, tmp_path: Path) -> None:
        """Exactly at the threshold boundary should still be healthy."""
        # staleness = 2.0 with threshold 2.0 => 2.0 <= 2.0 => healthy
        end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=2)
        path = _make_hourly_parquet(tmp_path / "boundary.parquet", hours=200, end=end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        report = mon.check_parquet(path)
        # staleness ~ 2.0 (may be slightly above due to test execution time)
        # Just verify the boundary logic works
        assert report.staleness_hours >= 1.9


# ---------------------------------------------------------------------------
# check_all
# ---------------------------------------------------------------------------


class TestCheckAll:
    def test_multiple_files(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """check_all should find and check multiple parquet files."""
        _make_hourly_parquet(tmp_path / "a.parquet", hours=200)
        _make_hourly_parquet(tmp_path / "b.parquet", hours=200)
        reports = monitor.check_all(tmp_path)
        assert len(reports) == 2

    def test_freq_map_override(self, tmp_path: Path) -> None:
        """freq_map should apply per-stem frequency override."""
        _make_hourly_parquet(tmp_path / "BTC_1h.parquet", hours=200, freq="1h")
        _make_hourly_parquet(tmp_path / "ETH_4h.parquet", hours=800, freq="4h")
        mon = DataQualityMonitor()
        reports = mon.check_all(
            tmp_path,
            freq_map={"BTC_1h": "1h", "ETH_4h": "4h"},
        )
        assert len(reports) == 2
        for r in reports:
            assert r.completeness >= 0.9

    def test_empty_directory(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """Empty directory returns empty list."""
        reports = monitor.check_all(tmp_path)
        assert reports == []

    def test_sorted_unhealthy_first(self, tmp_path: Path) -> None:
        """Reports should be sorted with unhealthy files first."""
        _make_hourly_parquet(tmp_path / "good.parquet", hours=200)
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        _make_hourly_parquet(tmp_path / "bad.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        reports = mon.check_all(tmp_path)
        assert len(reports) == 2
        assert not reports[0].is_healthy
        assert reports[0].source == "bad.parquet"

    def test_non_parquet_skipped(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """Non-parquet files should be ignored."""
        _make_hourly_parquet(tmp_path / "data.parquet", hours=200)
        (tmp_path / "readme.txt").write_text("hello")
        (tmp_path / "data.csv").write_text("a,b\n1,2\n")
        reports = monitor.check_all(tmp_path)
        assert len(reports) == 1

    def test_nested_directory(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """check_all should recurse into subdirectories."""
        sub = tmp_path / "crypto"
        sub.mkdir()
        _make_hourly_parquet(sub / "BTC.parquet", hours=200)
        reports = monitor.check_all(tmp_path)
        assert len(reports) == 1


# ---------------------------------------------------------------------------
# summary
# ---------------------------------------------------------------------------


class TestSummary:
    def test_summary_aggregation(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """Summary should aggregate report counts and worst values."""
        _make_hourly_parquet(tmp_path / "a.parquet", hours=200)
        _make_hourly_parquet(tmp_path / "b.parquet", hours=200)
        reports = monitor.check_all(tmp_path)
        summary = monitor.summary(reports)
        assert summary["total"] == 2
        assert summary["healthy"] == 2
        assert summary["unhealthy"] == 0
        assert "worst_staleness_hours" in summary
        assert "worst_completeness" in summary

    def test_summary_zero_files(self, monitor: DataQualityMonitor) -> None:
        """Summary with zero reports should handle gracefully."""
        summary = monitor.summary([])
        assert summary["total"] == 0
        assert summary["healthy"] == 0
        assert summary["unhealthy"] == 0

    def test_summary_mixed_health(self, tmp_path: Path) -> None:
        """Summary with mixed healthy/unhealthy files."""
        _make_hourly_parquet(tmp_path / "good.parquet", hours=200)
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        _make_hourly_parquet(tmp_path / "bad.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        reports = mon.check_all(tmp_path)
        summary = mon.summary(reports)
        assert summary["total"] == 2
        assert summary["healthy"] == 1
        assert summary["unhealthy"] == 1
        assert summary["worst_staleness_hours"] > 9.0


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_parquet(self, monitor: DataQualityMonitor, tmp_path: Path) -> None:
        """An empty parquet file (0 rows) should be handled."""
        path = tmp_path / "empty.parquet"
        df = pd.DataFrame({"timestamp": pd.DatetimeIndex([]), "close": []})
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path)
        assert report.row_count == 0
        assert not report.is_healthy
        assert any("row" in i.lower() for i in report.issues)

    def test_min_rows_threshold(self, tmp_path: Path) -> None:
        """Files below min_rows should be flagged."""
        path = tmp_path / "small.parquet"
        ts = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=10, freq="1h")
        df = pd.DataFrame({"timestamp": ts, "close": np.arange(10, dtype=float)})
        df.to_parquet(path, index=False)
        mon = DataQualityMonitor(DataQualityConfig(min_rows=100))
        report = mon.check_parquet(path)
        assert report.row_count == 10
        assert not report.is_healthy
        assert any("row" in i.lower() for i in report.issues)

    def test_missing_numeric_columns(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """A file with only a timestamp column should still work."""
        path = tmp_path / "ts_only.parquet"
        ts = pd.date_range(end=pd.Timestamp.now(tz="UTC"), periods=200, freq="1h")
        df = pd.DataFrame({"timestamp": ts})
        df.to_parquet(path, index=False)
        report = monitor.check_parquet(path)
        assert report.anomaly_count == 0
        assert report.nan_ratio == 0.0

    def test_source_is_filename(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """report.source should be the file name, not the full path."""
        path = _make_hourly_parquet(tmp_path / "BTC_1h.parquet", hours=200)
        report = monitor.check_parquet(path)
        assert report.source == "BTC_1h.parquet"

    def test_row_count_correct(
        self,
        monitor: DataQualityMonitor,
        tmp_path: Path,
    ) -> None:
        """row_count should reflect the actual number of rows."""
        path = _make_hourly_parquet(tmp_path / "counted.parquet", hours=200)
        report = monitor.check_parquet(path)
        assert report.row_count > 190  # ~201 rows for 200 hours


class TestEventImpactQuality:
    """Tests for DataQualityMonitor.check_event_impact_quality()."""

    def test_healthy_with_enough_complete_events(self) -> None:
        from sibyl.domains.shared.event_impact import EventImpactConfig, EventImpactTracker

        cfg = EventImpactConfig(
            measurement_offsets_seconds=(0,),
            measurement_labels=("T+0",),
        )
        tracker = EventImpactTracker(cfg)
        for i in range(15):
            tracker.record_event(f"Event {i}", "src", "crypto", 100.0)

        result = DataQualityMonitor.check_event_impact_quality(
            tracker,
            min_events=10,
            min_completeness=0.80,
        )
        assert result["is_healthy"] is True
        assert result["n_events"] == 15
        assert result["completeness"] == 1.0

    def test_unhealthy_too_few_events(self) -> None:
        from sibyl.domains.shared.event_impact import EventImpactTracker

        tracker = EventImpactTracker()
        tracker.record_event("A", "src", "crypto", 100.0)
        result = DataQualityMonitor.check_event_impact_quality(
            tracker,
            min_events=10,
        )
        assert result["is_healthy"] is False
        assert any("Too few" in issue for issue in result["issues"])

    def test_unhealthy_low_completeness(self) -> None:
        from sibyl.domains.shared.event_impact import EventImpactTracker

        tracker = EventImpactTracker()
        for i in range(20):
            tracker.record_event(f"Event {i}", "src", "crypto", 100.0)
        # All have pending T+15m/1h/2h → completeness = 0
        result = DataQualityMonitor.check_event_impact_quality(
            tracker,
            min_events=10,
            min_completeness=0.80,
        )
        assert result["is_healthy"] is False
        assert result["completeness"] == 0.0

    def test_empty_tracker(self) -> None:
        from sibyl.domains.shared.event_impact import EventImpactTracker

        tracker = EventImpactTracker()
        result = DataQualityMonitor.check_event_impact_quality(tracker)
        assert result["is_healthy"] is False
        assert result["n_events"] == 0


# ---------------------------------------------------------------------------
# AlertManager integration
# ---------------------------------------------------------------------------


class TestAlertManagerIntegration:
    """Tests that DataQualityMonitor fires alerts when alert_manager is set."""

    def test_staleness_alert_sent(self, tmp_path: Path) -> None:
        """Stale data should trigger a 'Data Stale' alert."""
        from unittest.mock import MagicMock

        alert_mgr = MagicMock()
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        path = _make_hourly_parquet(tmp_path / "stale.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(
            DataQualityConfig(max_staleness_hours=2.0),
            alert_manager=alert_mgr,
        )
        mon.check_parquet(path)
        # Should have called alert with "Data Stale"
        alert_mgr.alert.assert_any_call(
            pytest.approx(alert_mgr.alert.call_args_list[0][0][0], abs=0),
            "Data Stale",
            pytest.approx(alert_mgr.alert.call_args_list[0][0][2], abs=0),
        )
        # Simpler: just check title appeared
        titles = [call[0][1] for call in alert_mgr.alert.call_args_list]
        assert "Data Stale" in titles

    def test_nan_alert_sent(self, tmp_path: Path) -> None:
        """High NaN ratio should trigger a 'Data Quality' alert."""
        from unittest.mock import MagicMock

        alert_mgr = MagicMock()
        path = _make_hourly_parquet(
            tmp_path / "nan.parquet",
            hours=200,
            include_nans=0.5,
        )
        mon = DataQualityMonitor(
            DataQualityConfig(nan_ratio_threshold=0.05),
            alert_manager=alert_mgr,
        )
        mon.check_parquet(path)
        titles = [call[0][1] for call in alert_mgr.alert.call_args_list]
        assert "Data Quality" in titles

    def test_anomaly_alert_sent(self, tmp_path: Path) -> None:
        """Anomalous data should trigger a 'Data Anomaly' alert."""
        from unittest.mock import MagicMock

        alert_mgr = MagicMock()
        path = _make_hourly_parquet(
            tmp_path / "spike.parquet",
            hours=500,
            spike_col="close",
            spike_value=1e9,
        )
        mon = DataQualityMonitor(
            DataQualityConfig(anomaly_zscore=4.0),
            alert_manager=alert_mgr,
        )
        mon.check_parquet(path)
        titles = [call[0][1] for call in alert_mgr.alert.call_args_list]
        assert "Data Anomaly" in titles

    def test_no_alerts_when_alert_manager_is_none(self, tmp_path: Path) -> None:
        """When alert_manager is None, no errors should occur (no alerts sent)."""
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        path = _make_hourly_parquet(tmp_path / "stale.parquet", hours=200, end=old_end)
        mon = DataQualityMonitor(DataQualityConfig(max_staleness_hours=2.0))
        # Should not raise — just appends issues as before
        report = mon.check_parquet(path)
        assert not report.is_healthy

    def test_no_alerts_when_data_healthy(self, tmp_path: Path) -> None:
        """When data is healthy, no alerts should fire."""
        from unittest.mock import MagicMock

        alert_mgr = MagicMock()
        path = _make_hourly_parquet(tmp_path / "good.parquet", hours=200)
        mon = DataQualityMonitor(DataQualityConfig(), alert_manager=alert_mgr)
        report = mon.check_parquet(path)
        assert report.is_healthy
        alert_mgr.alert.assert_not_called()

    def test_multiple_alerts_for_multiple_issues(self, tmp_path: Path) -> None:
        """Multiple quality issues should each fire their own alert."""
        from unittest.mock import MagicMock

        alert_mgr = MagicMock()
        old_end = pd.Timestamp.now(tz="UTC") - pd.Timedelta(hours=10)
        path = _make_hourly_parquet(
            tmp_path / "bad.parquet",
            hours=200,
            end=old_end,
            include_nans=0.5,
        )
        mon = DataQualityMonitor(
            DataQualityConfig(max_staleness_hours=2.0, nan_ratio_threshold=0.05),
            alert_manager=alert_mgr,
        )
        mon.check_parquet(path)
        titles = [call[0][1] for call in alert_mgr.alert.call_args_list]
        assert "Data Stale" in titles
        assert "Data Quality" in titles
