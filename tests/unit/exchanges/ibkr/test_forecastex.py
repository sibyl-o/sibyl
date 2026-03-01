"""Tests for ForecastEx BUY-only logic and APY tracking."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.exchanges.ibkr.forecastex import APYRecord, ForecastExHelper
from sibyl.markets.base import Side


class TestForecastExHelper:
    """Test BUY-only exit conversion and APY tracking."""

    @pytest.fixture()
    def helper(self) -> ForecastExHelper:
        return ForecastExHelper()

    # ---------------------------------------------------------------
    # BUY-only exit resolution
    # ---------------------------------------------------------------

    def test_buy_passes_through(self, helper: ForecastExHelper):
        side, cid = helper.resolve_exit(Side.BUY, "FED-RATE-YES")
        assert side == Side.BUY
        assert cid == "FED-RATE-YES"

    def test_yes_passes_through(self, helper: ForecastExHelper):
        side, cid = helper.resolve_exit(Side.YES, "FED-RATE-YES")
        assert side == Side.BUY
        assert cid == "FED-RATE-YES"

    def test_sell_yes_becomes_buy_no(self, helper: ForecastExHelper):
        side, cid = helper.resolve_exit(Side.SELL, "FED-RATE-YES")
        assert side == Side.BUY
        assert cid == "FED-RATE-NO"

    def test_sell_no_becomes_buy_yes(self, helper: ForecastExHelper):
        side, cid = helper.resolve_exit(Side.SELL, "FED-RATE-NO")
        assert side == Side.BUY
        assert cid == "FED-RATE-YES"

    def test_no_passes_through_as_buy(self, helper: ForecastExHelper):
        """Side.NO triggers sell → buy-opposing logic."""
        side, cid = helper.resolve_exit(Side.NO, "FED-RATE-YES")
        assert side == Side.BUY
        assert cid == "FED-RATE-NO"

    # ---------------------------------------------------------------
    # Opposing contract derivation
    # ---------------------------------------------------------------

    def test_opposing_yes_suffix(self, helper: ForecastExHelper):
        result = helper._get_opposing_contract("WEATHER-TEMP-90-YES")
        assert result == "WEATHER-TEMP-90-NO"

    def test_opposing_no_suffix(self, helper: ForecastExHelper):
        result = helper._get_opposing_contract("WEATHER-TEMP-90-NO")
        assert result == "WEATHER-TEMP-90-YES"

    def test_opposing_y_infix(self, helper: ForecastExHelper):
        result = helper._get_opposing_contract("CPI-Y-ABOVE3")
        assert result == "CPI-N-ABOVE3"

    def test_opposing_n_infix(self, helper: ForecastExHelper):
        result = helper._get_opposing_contract("CPI-N-ABOVE3")
        assert result == "CPI-Y-ABOVE3"

    def test_opposing_fallback(self, helper: ForecastExHelper):
        result = helper._get_opposing_contract("UNKNOWN-FORMAT")
        assert result == "UNKNOWN-FORMAT-opposing"

    # ---------------------------------------------------------------
    # APY tracking
    # ---------------------------------------------------------------

    def test_track_and_query_interest(self, helper: ForecastExHelper):
        helper.track_position("FED-RATE-YES", 10000)  # $100 position
        # Interest at 3.83% APY: daily = 10000 * 0.0383/365 ≈ 1.05¢
        interest = helper.get_interest_earned("FED-RATE-YES")
        assert interest >= 0  # Just opened, might be 0

    def test_untracked_position_returns_zero(self, helper: ForecastExHelper):
        assert helper.get_interest_earned("NONEXISTENT") == 0
        assert helper.get_effective_cost("NONEXISTENT") == 0

    def test_effective_cost_less_than_initial(self, helper: ForecastExHelper):
        helper.track_position("TEST", 10000)
        cost = helper.get_effective_cost("TEST")
        assert cost <= 10000

    # ---------------------------------------------------------------
    # Static APY calculation
    # ---------------------------------------------------------------

    def test_apy_carry_30_days(self):
        # $100 position for 30 days at 3.83% APY
        carry = ForecastExHelper.apy_carry_for_value(10000, 30.0)
        # 10000 * 0.0383/365 * 30 ≈ 31.5 cents
        assert 25 <= carry <= 40

    def test_apy_carry_zero_days(self):
        assert ForecastExHelper.apy_carry_for_value(10000, 0.0) == 0

    def test_apy_carry_one_year(self):
        carry = ForecastExHelper.apy_carry_for_value(10000, 365.0)
        # Should be close to 3.83% of $100 = 383 cents
        assert 375 <= carry <= 390

    def test_fee_constant(self):
        assert ForecastExHelper.FEE_PER_PAIRING_CENTS == 1


class TestAPYRecord:
    """Test APY record calculations."""

    def test_days_held(self):
        record = APYRecord(
            position_value_cents=10000,
            start_date=datetime.now(UTC) - timedelta(days=10),
        )
        assert 9.9 <= record.days_held <= 10.1

    def test_interest_earned_10_days(self):
        record = APYRecord(
            position_value_cents=10000,
            start_date=datetime.now(UTC) - timedelta(days=10),
        )
        interest = record.interest_earned_cents
        # 10000 * 0.0383/365 * 10 ≈ 10.5 cents
        assert 8 <= interest <= 13

    def test_interest_zero_at_start(self):
        record = APYRecord(position_value_cents=10000)
        assert record.interest_earned_cents == 0

    def test_effective_cost_decreases(self):
        record = APYRecord(
            position_value_cents=10000,
            start_date=datetime.now(UTC) - timedelta(days=30),
        )
        assert record.effective_cost_cents < 10000
