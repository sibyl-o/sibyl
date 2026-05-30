"""Tests for the shared pnl_history parse + window helpers.

Regression guard for CRITICAL-1 (audit 2026-05-30): the writer emits ``ts``
as an ISO-8601 string, but two readers parsed it with ``float()`` inside a
swallowing ``except``, dropping every row and collapsing day/week/month P&L
to the all-time figure.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sibyl.monitoring.pnl_history import pnl_window_cents, row_ts_epoch


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class TestRowTsEpoch:
    def test_iso_string_with_tz(self) -> None:
        dt = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        assert row_ts_epoch({"ts": dt.isoformat()}) == dt.timestamp()

    def test_iso_string_with_z_suffix(self) -> None:
        got = row_ts_epoch({"ts": "2026-05-30T12:00:00Z"})
        assert got == datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC).timestamp()

    def test_iso_string_naive_assumed_utc(self) -> None:
        got = row_ts_epoch({"ts": "2026-05-30T12:00:00"})
        assert got == datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC).timestamp()

    def test_numeric_epoch_passthrough(self) -> None:
        assert row_ts_epoch({"ts": 1_717_000_000}) == 1_717_000_000.0
        assert row_ts_epoch({"ts": 1_717_000_000.5}) == 1_717_000_000.5

    def test_numeric_string(self) -> None:
        assert row_ts_epoch({"ts": "1717000000"}) == 1_717_000_000.0

    def test_timestamp_alias_key(self) -> None:
        dt = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        assert row_ts_epoch({"timestamp": dt.isoformat()}) == dt.timestamp()

    def test_unparseable_returns_none(self) -> None:
        assert row_ts_epoch({"ts": "not-a-date"}) is None
        assert row_ts_epoch({"ts": None}) is None
        assert row_ts_epoch({}) is None
        assert row_ts_epoch("not-a-dict") is None
        # bool is not a valid epoch
        assert row_ts_epoch({"ts": True}) is None


class TestPnlWindowCents:
    def test_windows_diverge_on_iso_history(self) -> None:
        """The core CRITICAL-1 regression: with >30d of ISO history and a
        book that moved recently, day/week/month P&L must differ — they all
        collapsed to the all-time figure under the float() bug.
        """
        now = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        now_s = now.timestamp()
        # equity walked: 1000 (40d ago) → 1100 (10d ago) → 1180 (2d ago)
        #                → 1200 (1h ago)
        history = [
            {"ts": _iso(now - timedelta(days=40)), "equity_cents": 100_000},
            {"ts": _iso(now - timedelta(days=10)), "equity_cents": 110_000},
            {"ts": _iso(now - timedelta(days=2)), "equity_cents": 118_000},
            {"ts": _iso(now - timedelta(hours=1)), "equity_cents": 120_000},
        ]
        current = 120_000

        day = pnl_window_cents(history, current, 24 * 3600, now_s)
        wk = pnl_window_cents(history, current, 7 * 24 * 3600, now_s)
        mo = pnl_window_cents(history, current, 30 * 24 * 3600, now_s)

        # day: ref = newest row older than 24h = 118_000 (2d ago) → +2_000
        assert day == 2_000
        # week: ref = 110_000 (10d ago) → +10_000
        assert wk == 10_000
        # month: ref = 100_000 (40d ago) → +20_000
        assert mo == 20_000
        # The bug made all three equal; assert they no longer are.
        assert day != wk != mo

    def test_empty_history_is_zero(self) -> None:
        assert pnl_window_cents([], 100_000, 24 * 3600, 1_717_000_000) == 0

    def test_all_history_inside_window_uses_oldest(self) -> None:
        now = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        now_s = now.timestamp()
        history = [
            {"ts": _iso(now - timedelta(hours=3)), "equity_cents": 100_000},
            {"ts": _iso(now - timedelta(hours=1)), "equity_cents": 105_000},
        ]
        # 24h window — both rows are inside it; ref = oldest = 100_000.
        assert pnl_window_cents(history, 105_000, 24 * 3600, now_s) == 5_000

    def test_unparseable_rows_skipped_not_fatal(self) -> None:
        now = datetime(2026, 5, 30, 12, 0, 0, tzinfo=UTC)
        now_s = now.timestamp()
        history = [
            {"ts": "garbage", "equity_cents": 999_999},
            {"ts": _iso(now - timedelta(days=2)), "equity_cents": 100_000},
            {"ts": _iso(now - timedelta(hours=1)), "equity_cents": 110_000},
        ]
        # garbage row ignored; day ref = 100_000 → +10_000
        assert pnl_window_cents(history, 110_000, 24 * 3600, now_s) == 10_000
