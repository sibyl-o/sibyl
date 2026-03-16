"""Tests for Kelly criterion adapted for options positions."""

from __future__ import annotations

import pytest

from sibyl.trading.kelly_options import (
    KellyOptionsCalculator,
    KellyOptionsConfig,
    KellyOptionsResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def calc() -> KellyOptionsCalculator:
    """Default calculator."""
    return KellyOptionsCalculator()


@pytest.fixture
def config() -> KellyOptionsConfig:
    """Default config for inspection."""
    return KellyOptionsConfig()


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestConfigDefaults:
    def test_default_max_premium_pct(self, config: KellyOptionsConfig) -> None:
        assert config.max_premium_pct == 0.05

    def test_default_min_expected_value(self, config: KellyOptionsConfig) -> None:
        assert config.min_expected_value == 0.10

    def test_default_vol_scaling(self, config: KellyOptionsConfig) -> None:
        assert config.vol_scaling is True

    def test_default_time_decay(self, config: KellyOptionsConfig) -> None:
        assert config.time_decay_adjustment is True

    def test_default_max_kelly(self, config: KellyOptionsConfig) -> None:
        assert config.max_kelly_fraction == 0.25

    def test_config_is_frozen(self, config: KellyOptionsConfig) -> None:
        with pytest.raises(AttributeError):
            config.max_premium_pct = 0.99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# kelly_fraction_binary
# ---------------------------------------------------------------------------


class TestKellyFractionBinary:
    def test_fair_bet_no_edge(self, calc: KellyOptionsCalculator) -> None:
        """50/50 with 1:1 payout → Kelly = 0."""
        f = calc.kelly_fraction_binary(0.5, 1.0)
        assert f == pytest.approx(0.0, abs=1e-9)

    def test_positive_edge(self, calc: KellyOptionsCalculator) -> None:
        """60% win with 1:1 payout → f = 0.2."""
        f = calc.kelly_fraction_binary(0.6, 1.0)
        assert f == pytest.approx(0.2, abs=1e-9)

    def test_large_edge(self, calc: KellyOptionsCalculator) -> None:
        """80% win with 2:1 payout → (0.8*2-0.2)/2 = 0.7."""
        f = calc.kelly_fraction_binary(0.8, 2.0)
        assert f == pytest.approx(0.7, abs=1e-9)

    def test_negative_edge(self, calc: KellyOptionsCalculator) -> None:
        """30% win with 1:1 payout → negative (don't bet)."""
        f = calc.kelly_fraction_binary(0.3, 1.0)
        assert f < 0

    def test_zero_payout_ratio(self, calc: KellyOptionsCalculator) -> None:
        f = calc.kelly_fraction_binary(0.8, 0.0)
        assert f == 0.0

    def test_certainty(self, calc: KellyOptionsCalculator) -> None:
        """p=1 → f = 1.0 regardless of payout."""
        f = calc.kelly_fraction_binary(1.0, 2.0)
        assert f == pytest.approx(1.0, abs=1e-9)


# ---------------------------------------------------------------------------
# time_decay_adjustment
# ---------------------------------------------------------------------------


class TestTimeDecayAdjustment:
    def test_dte_zero_returns_zero(self, calc: KellyOptionsCalculator) -> None:
        assert calc.time_decay_adjustment(0.2, 0) == 0.0

    def test_dte_30_no_reduction(self, calc: KellyOptionsCalculator) -> None:
        assert calc.time_decay_adjustment(0.2, 30) == pytest.approx(0.2)

    def test_dte_60_no_reduction(self, calc: KellyOptionsCalculator) -> None:
        """DTE > 30 still capped at factor = 1.0."""
        assert calc.time_decay_adjustment(0.2, 60) == pytest.approx(0.2)

    def test_dte_15_halves(self, calc: KellyOptionsCalculator) -> None:
        """DTE = 15 → factor = 0.5 → half Kelly."""
        assert calc.time_decay_adjustment(0.2, 15) == pytest.approx(0.1)

    def test_short_dte_reduces_size(self, calc: KellyOptionsCalculator) -> None:
        k_long = calc.time_decay_adjustment(0.2, 30)
        k_short = calc.time_decay_adjustment(0.2, 7)
        assert k_short < k_long


# ---------------------------------------------------------------------------
# vol_scale
# ---------------------------------------------------------------------------


class TestVolScale:
    def test_iv_equals_rv_no_change(self, calc: KellyOptionsCalculator) -> None:
        assert calc.vol_scale(0.2, 0.3, 0.3) == pytest.approx(0.2)

    def test_iv_gt_rv_reduces(self, calc: KellyOptionsCalculator) -> None:
        """IV=0.4, RV=0.2 → factor=0.5 → half Kelly."""
        result = calc.vol_scale(0.2, 0.4, 0.2)
        assert result == pytest.approx(0.1)

    def test_iv_lt_rv_increases(self, calc: KellyOptionsCalculator) -> None:
        """IV=0.2, RV=0.3 → factor=1.5 → 1.5x Kelly."""
        result = calc.vol_scale(0.2, 0.2, 0.3)
        assert result == pytest.approx(0.3)

    def test_factor_capped_at_1_5(self, calc: KellyOptionsCalculator) -> None:
        """Even if RV >> IV, factor capped at 1.5."""
        result = calc.vol_scale(0.2, 0.1, 1.0)
        assert result == pytest.approx(0.3)  # 0.2 * 1.5

    def test_factor_floored_at_0_5(self, calc: KellyOptionsCalculator) -> None:
        """Even if IV >> RV, factor floored at 0.5."""
        result = calc.vol_scale(0.2, 1.0, 0.1)
        assert result == pytest.approx(0.1)  # 0.2 * 0.5

    def test_iv_zero_no_change(self, calc: KellyOptionsCalculator) -> None:
        """IV = 0 → return unchanged."""
        assert calc.vol_scale(0.2, 0.0, 0.3) == pytest.approx(0.2)

    def test_rv_zero_no_change(self, calc: KellyOptionsCalculator) -> None:
        """RV = 0 → return unchanged."""
        assert calc.vol_scale(0.2, 0.3, 0.0) == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# size_position
# ---------------------------------------------------------------------------


class TestSizePosition:
    def test_contracts_non_negative(self, calc: KellyOptionsCalculator) -> None:
        result = calc.size_position(
            probability=0.3,
            strike=100.0,
            premium=5.0,
            spot=100.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts >= 0

    def test_contracts_is_integer(self, calc: KellyOptionsCalculator) -> None:
        result = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert isinstance(result.contracts, int)

    def test_positive_edge_produces_contracts(self) -> None:
        """Strong edge with low min_ev should produce contracts."""
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts > 0

    def test_premium_cap_respected(self) -> None:
        """Even with large Kelly, total premium <= max_premium_pct * portfolio."""
        config = KellyOptionsConfig(
            max_premium_pct=0.02,
            max_kelly_fraction=1.0,
            min_expected_value=0.01,
        )
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.9,
            strike=200.0,
            premium=2.0,
            spot=190.0,
            dte=30,
            portfolio_value=50_000.0,
        )
        # Max premium budget = 0.02 * 50000 = 1000
        # Contract cost = 2 * 100 = 200
        # Max contracts from cap = floor(1000/200) = 5
        assert result.premium <= 0.02 * 50_000.0 + 1e-9

    def test_low_ev_zero_contracts(self, calc: KellyOptionsCalculator) -> None:
        """If EV is below threshold, return 0 contracts."""
        result = calc.size_position(
            probability=0.51,
            strike=100.0,
            premium=50.0,
            spot=100.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts == 0

    def test_zero_premium_returns_zero(self, calc: KellyOptionsCalculator) -> None:
        result = calc.size_position(
            probability=0.7,
            strike=100.0,
            premium=0.0,
            spot=100.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts == 0

    def test_zero_portfolio_returns_zero(self, calc: KellyOptionsCalculator) -> None:
        result = calc.size_position(
            probability=0.7,
            strike=100.0,
            premium=5.0,
            spot=100.0,
            dte=30,
            portfolio_value=0.0,
        )
        assert result.contracts == 0

    def test_probability_zero(self, calc: KellyOptionsCalculator) -> None:
        result = calc.size_position(
            probability=0.0,
            strike=100.0,
            premium=5.0,
            spot=100.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts == 0

    def test_probability_one(self) -> None:
        """p=1 means certain profit → should produce contracts."""
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=1.0,
            strike=150.0,
            premium=3.0,
            spot=140.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.contracts > 0
        assert result.kelly_fraction == pytest.approx(1.0, abs=1e-9)

    def test_dte_zero_returns_zero(self) -> None:
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.8,
            strike=150.0,
            premium=3.0,
            spot=140.0,
            dte=0,
            portfolio_value=100_000.0,
        )
        assert result.contracts == 0

    def test_large_portfolio_more_contracts(self) -> None:
        """Bigger portfolio → more contracts (all else equal)."""
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)

        small = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=50_000.0,
        )
        large = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=500_000.0,
        )
        assert large.contracts >= small.contracts

    def test_vol_scaling_iv_gt_rv(self) -> None:
        """High IV reduces contracts vs no vol scaling."""
        config_no_vol = KellyOptionsConfig(
            vol_scaling=False,
            min_expected_value=0.01,
        )
        config_vol = KellyOptionsConfig(
            vol_scaling=True,
            min_expected_value=0.01,
        )
        calc_no = KellyOptionsCalculator(config_no_vol)
        calc_vol = KellyOptionsCalculator(config_vol)

        base = calc_no.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=200_000.0,
            iv=0.5,
            rv=0.25,
        )
        scaled = calc_vol.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=200_000.0,
            iv=0.5,
            rv=0.25,
        )
        assert scaled.contracts <= base.contracts

    def test_greeks_impact_has_all_keys(self) -> None:
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        for key in ("delta", "gamma", "theta", "vega"):
            assert key in result.greeks_impact

    def test_result_dataclass_fields(self) -> None:
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=3.0,
            spot=145.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert isinstance(result, KellyOptionsResult)
        assert isinstance(result.kelly_fraction, float)
        assert isinstance(result.expected_value, float)
        assert isinstance(result.risk_adjusted_size, float)
        assert isinstance(result.premium, float)


# ---------------------------------------------------------------------------
# multi_leg_size
# ---------------------------------------------------------------------------


class TestMultiLegSize:
    def test_empty_legs_returns_empty(self, calc: KellyOptionsCalculator) -> None:
        assert calc.multi_leg_size([], 100_000.0) == {}

    def test_single_leg(self) -> None:
        config = KellyOptionsConfig(min_expected_value=0.0)
        calc = KellyOptionsCalculator(config=config)
        legs = [
            {
                "name": "long_call",
                "probability": 0.7,
                "premium": 3.0,
                "direction": 1.0,
                "payout_ratio": 2.0,
            },
        ]
        result = calc.multi_leg_size(legs, 100_000.0)
        assert "long_call" in result
        assert result["long_call"] >= 0

    def test_spread_structure(self) -> None:
        """Bull call spread: long lower strike, short higher strike."""
        config = KellyOptionsConfig(min_expected_value=0.0)
        calc = KellyOptionsCalculator(config=config)
        legs = [
            {
                "name": "long_call_100",
                "probability": 0.6,
                "premium": 5.0,
                "direction": 1.0,
                "payout_ratio": 1.5,
            },
            {
                "name": "short_call_110",
                "probability": 0.4,
                "premium": 2.0,
                "direction": -1.0,
                "payout_ratio": 1.5,
            },
        ]
        result = calc.multi_leg_size(legs, 100_000.0)
        # Both legs get same number of units
        assert result["long_call_100"] == result["short_call_110"]

    def test_zero_portfolio_returns_zero(self, calc: KellyOptionsCalculator) -> None:
        legs = [{"name": "leg", "probability": 0.7, "premium": 3.0, "direction": 1.0}]
        result = calc.multi_leg_size(legs, 0.0)
        assert result == {}

    def test_all_units_non_negative(self) -> None:
        config = KellyOptionsConfig(min_expected_value=0.0)
        calc = KellyOptionsCalculator(config=config)
        legs = [
            {"name": f"leg_{i}", "probability": 0.55, "premium": 5.0, "direction": 1.0}
            for i in range(3)
        ]
        result = calc.multi_leg_size(legs, 100_000.0)
        for v in result.values():
            assert v >= 0


# ---------------------------------------------------------------------------
# Greeks
# ---------------------------------------------------------------------------


class TestGreeksApproximation:
    def test_theta_is_negative(self) -> None:
        """Theta should be negative for long options."""
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.7,
            strike=150.0,
            premium=5.0,
            spot=148.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        if result.contracts > 0:
            assert result.greeks_impact["theta"] < 0

    def test_delta_positive_for_itm(self) -> None:
        """High probability → high delta."""
        config = KellyOptionsConfig(min_expected_value=0.01)
        calc = KellyOptionsCalculator(config=config)
        result = calc.size_position(
            probability=0.9,
            strike=150.0,
            premium=5.0,
            spot=155.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        if result.contracts > 0:
            assert result.greeks_impact["delta"] > 0

    def test_zero_contracts_zero_greeks(self, calc: KellyOptionsCalculator) -> None:
        """Zero contracts → all greeks zero."""
        result = calc.size_position(
            probability=0.0,
            strike=100.0,
            premium=5.0,
            spot=100.0,
            dte=30,
            portfolio_value=100_000.0,
        )
        assert result.greeks_impact == {
            "delta": 0.0,
            "gamma": 0.0,
            "theta": 0.0,
            "vega": 0.0,
        }
