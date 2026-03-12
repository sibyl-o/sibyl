"""Tests for trading time vs calendar time (Cat 15.4)."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator


class TestTradingTimeCalendar:
    """Calendar time (default, 365 days / 8760 hours)."""

    def test_default_is_calendar(self):
        """Default constructor uses calendar time (crypto 24/7)."""
        calc = OptionsImpliedCalculator()
        assert calc._days_per_year == 365.0
        assert calc._hours_per_year == 8760.0

    def test_zscore_calendar_time(self):
        """Z-score with 365-day annualization."""
        calc = OptionsImpliedCalculator()
        prob = calc.zscore_prob(spot=100.0, target=110.0, iv=0.5, days_to_expiry=30)
        assert prob is not None
        assert 0.01 <= prob <= 0.99


class TestTradingTimeDays:
    """Trading time (252 days / 1638 hours)."""

    def test_trading_days_mode(self):
        """use_trading_days=True uses 252/1638."""
        calc = OptionsImpliedCalculator(use_trading_days=True)
        assert calc._days_per_year == 252.0
        assert calc._hours_per_year == 1638.0

    def test_zscore_trading_time(self):
        """Z-score with 252-day annualization."""
        calc = OptionsImpliedCalculator(use_trading_days=True)
        prob = calc.zscore_prob(spot=100.0, target=110.0, iv=0.5, days_to_expiry=30)
        assert prob is not None
        assert 0.01 <= prob <= 0.99

    def test_trading_vs_calendar_differ(self):
        """Trading time and calendar time produce different probabilities."""
        calc_cal = OptionsImpliedCalculator(use_trading_days=False)
        calc_td = OptionsImpliedCalculator(use_trading_days=True)

        prob_cal = calc_cal.zscore_prob(spot=100, target=110, iv=0.5, days_to_expiry=30)
        prob_td = calc_td.zscore_prob(spot=100, target=110, iv=0.5, days_to_expiry=30)

        assert prob_cal is not None
        assert prob_td is not None
        # Trading time has fewer days/year → larger T fraction → different prob
        assert prob_cal != pytest.approx(prob_td, abs=0.001)

    def test_bem_uses_hours_per_year(self):
        """Binary expected move respects hours_per_year setting."""
        calc_cal = OptionsImpliedCalculator(use_trading_days=False)
        calc_td = OptionsImpliedCalculator(use_trading_days=True)

        prob_cal = calc_cal._binary_expected_move(100, 105, 48.0, 0.6)
        prob_td = calc_td._binary_expected_move(100, 105, 48.0, 0.6)

        assert prob_cal is not None
        assert prob_td is not None
        assert prob_cal != pytest.approx(prob_td, abs=0.001)

    def test_implied_prob_uses_days_per_year(self):
        """Full implied_prob pipeline respects days_per_year."""
        calc = OptionsImpliedCalculator(use_trading_days=True)
        result = calc.implied_prob(spot=60000, target=65000, iv=0.6, days_to_expiry=7)
        assert result.n_methods > 0
        assert 0.01 <= result.consensus <= 0.99
