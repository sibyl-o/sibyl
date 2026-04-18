"""Unit tests for FestinaStalenessCheck (mocked DB)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from sibyl.supervisor.festina_check import (
    DEFAULT_STALENESS_THRESHOLD,
    FestinaStalenessCheck,
)

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _mock_db(row):
    db = MagicMock()
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchone.return_value = row
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db


class TestFreshness:
    def test_recent_run_is_not_stale(self):
        yesterday = NOW - timedelta(days=1)
        db = _mock_db(row=(yesterday,))
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        assert report.is_stale is False
        assert report.latest_run_at == yesterday
        assert report.age == timedelta(days=1)
        assert "fresh" in report.message

    def test_run_exactly_at_threshold_is_not_stale(self):
        at_threshold = NOW - DEFAULT_STALENESS_THRESHOLD
        db = _mock_db(row=(at_threshold,))
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        # Strictly > threshold is stale, so exactly-at-threshold is fresh.
        assert report.is_stale is False


class TestStaleness:
    def test_run_past_threshold_flagged_stale(self):
        two_weeks_ago = NOW - timedelta(days=14)
        db = _mock_db(row=(two_weeks_ago,))
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        assert report.is_stale is True
        assert report.age == timedelta(days=14)
        assert "weekly cadence broken" in report.message
        assert "14d" in report.message

    def test_no_runs_ever_is_stale(self):
        db = _mock_db(row=None)
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        assert report.is_stale is True
        assert report.latest_run_at is None
        assert report.age is None
        assert "never run" in report.message

    def test_custom_threshold_respected(self):
        three_days_ago = NOW - timedelta(days=3)
        db = _mock_db(row=(three_days_ago,))
        # 2-day threshold — 3 days is stale.
        probe = FestinaStalenessCheck(db=db, threshold=timedelta(days=2))
        report = probe.check(now=NOW)
        assert report.is_stale is True
        assert report.threshold == timedelta(days=2)


class TestEdgeCases:
    def test_naive_db_timestamp_treated_as_utc(self):
        # Defensive: if the TIMESTAMPTZ column somehow loses tz on a legacy
        # row, the probe doesn't crash with a tz-mismatch comparison.
        naive = datetime(2026, 4, 10, 12, 0, 0)  # no tzinfo
        db = _mock_db(row=(naive,))
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        assert report.is_stale is False  # 8d < 10d threshold
        # The probe should have assumed UTC.
        assert report.latest_run_at.tzinfo is not None

    def test_db_error_returns_probe_error_report(self, caplog):
        import logging

        db = MagicMock()
        db.get_connection.side_effect = ConnectionError("pg down")
        probe = FestinaStalenessCheck(db=db)
        with caplog.at_level(logging.WARNING, logger="sibyl.supervisor.festina_check"):
            report = probe.check(now=NOW)
        # Probe failure is NOT the same as "stale" — a PG burp shouldn't
        # fire the weekly-cadence-broken alert. But we surface it via
        # `probe_error=True` so callers can alert on sustained outage.
        assert report.is_stale is False
        assert report.probe_error is True
        assert "probe failed" in report.message
        # Verify the intended log line actually fired.
        assert any("DB query failed" in rec.message for rec in caplog.records)

    def test_fresh_report_has_probe_error_false(self):
        db = _mock_db(row=(NOW,))
        probe = FestinaStalenessCheck(db=db)
        report = probe.check(now=NOW)
        assert report.probe_error is False


class TestReportShape:
    def test_threshold_is_carried_through(self):
        db = _mock_db(row=(NOW,))
        probe = FestinaStalenessCheck(db=db, threshold=timedelta(days=5))
        report = probe.check(now=NOW)
        assert report.threshold == timedelta(days=5)
