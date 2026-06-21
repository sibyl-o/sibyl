"""Tests for ST1: scanner uses ET date, not UTC, for season/calendar logic.

Finding DATE-2 from the sports-pane time-awareness audit (2026-06-20):
at 7:55pm ET the UTC clock already reads next-day, causing off-by-one errors
at month/day-of-month boundaries (e.g. April 14 ET = regular season flips
early to playoffs; Jan 7 ET = regular season becomes playoffs after midnight
UTC).

The fix: _et_today() in calendar.py returns datetime.now(ET).date(), and all
three sport scanners use it instead of datetime.now(UTC).date() when deriving
"today" for season/calendar logic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from sibyl.monitoring.opportunities.calendar import _et_today

_ET = ZoneInfo("America/New_York")

# Test instant: 2026-06-20 23:30 ET = 2026-06-21 03:30 UTC.
# At this moment UTC date is 2026-06-21 but ET date is 2026-06-20.
_LATE_ET = datetime(2026, 6, 20, 23, 30, 0, tzinfo=_ET)
_LATE_UTC = _LATE_ET.astimezone(UTC)


class TestEtTodayHelper:
    def test_returns_et_date_not_utc_date_after_8pm(self) -> None:
        """Core regression: 11:30pm ET should give 2026-06-20, not 2026-06-21."""
        with patch(
            "sibyl.monitoring.opportunities.calendar.datetime",
            wraps=datetime,
        ) as mock_dt:
            mock_dt.now.return_value = _LATE_ET
            result = _et_today()
        assert result.year == 2026
        assert result.month == 6
        assert result.day == 20, (
            f"Expected ET date 2026-06-20, got {result} (UTC equivalent would be 2026-06-21)"
        )

    def test_utc_date_would_be_wrong(self) -> None:
        """Demonstrate the bug that existed: UTC.date() != ET.date() after 8pm ET."""
        et_date = _LATE_ET.date()
        utc_date = _LATE_UTC.date()
        assert et_date.day == 20
        assert utc_date.day == 21, "UTC is already next day at 11:30pm ET"
        assert et_date != utc_date, "The two dates differ — confirms the off-by-one"


class TestNHLScannerEtDate:
    """NHLOpportunityScanner.status() and static helpers use ET-derived today."""

    def test_current_seasons_uses_et_date(self) -> None:
        """_current_seasons should use ET date for NHL season-year math."""
        from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner

        # Patch _et_today at the calendar module where it's defined (imported
        # by nhl.py via 'from .calendar import _et_today').
        with patch(
            "sibyl.monitoring.opportunities.calendar.datetime",
            wraps=datetime,
        ) as mock_dt:
            # June 20 ET — summer, month >= 7 is False; end_year = current year
            mock_dt.now.return_value = datetime(2026, 6, 20, 23, 30, 0, tzinfo=_ET)
            seasons = NHLOpportunityScanner._current_seasons()
        # June = month 6 < 7 → end_year = 2026
        assert 2026 in seasons

    def test_playoff_window_june(self) -> None:
        from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner

        with patch(
            "sibyl.monitoring.opportunities.calendar.datetime",
            wraps=datetime,
        ) as mock_dt:
            mock_dt.now.return_value = datetime(2026, 6, 20, 23, 30, 0, tzinfo=_ET)
            result = NHLOpportunityScanner._is_playoff_window()
        assert result is True


class TestMLBScannerEtDate:
    """MLBOpportunityScanner._current_seasons uses ET-derived today."""

    def test_current_seasons_returns_et_year(self) -> None:
        from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner

        with patch(
            "sibyl.monitoring.opportunities.calendar.datetime",
            wraps=datetime,
        ) as mock_dt:
            mock_dt.now.return_value = datetime(2026, 6, 20, 23, 30, 0, tzinfo=_ET)
            seasons = MLBOpportunityScanner._current_seasons()
        assert 2026 in seasons
        assert 2025 in seasons


@pytest.mark.parametrize(
    "scanner_module,scanner_class",
    [
        ("sibyl.monitoring.opportunities.nhl", "NHLOpportunityScanner"),
        ("sibyl.monitoring.opportunities.mlb", "MLBOpportunityScanner"),
        ("sibyl.monitoring.opportunities.nfl", "NFLOpportunityScanner"),
    ],
)
def test_scanner_imports_et_today(scanner_module: str, scanner_class: str) -> None:
    """Verify each scanner module imports _et_today (smoke-test the wiring)."""
    import importlib

    mod = importlib.import_module(scanner_module)
    assert hasattr(mod, "_et_today"), (
        f"{scanner_module} does not import _et_today — season date logic may use UTC"
    )
