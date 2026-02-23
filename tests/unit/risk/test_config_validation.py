"""Tests for risk config dataclass validation (__post_init__)."""

from __future__ import annotations

import pytest

from sibyl.risk.feature_health import HealthConfig
from sibyl.risk.liquidity_gate import LiquidityConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.tail_risk import TailRiskConfig

# ============================================================
# TailRiskConfig
# ============================================================


class TestTailRiskConfigValidation:
    def test_valid_defaults(self):
        """Default config passes validation."""
        config = TailRiskConfig()
        assert config.cvar_confidence == 0.95

    def test_cvar_confidence_zero(self):
        with pytest.raises(ValueError, match="cvar_confidence"):
            TailRiskConfig(cvar_confidence=0.0)

    def test_cvar_confidence_one(self):
        with pytest.raises(ValueError, match="cvar_confidence"):
            TailRiskConfig(cvar_confidence=1.0)

    def test_threshold_quantile_negative(self):
        with pytest.raises(ValueError, match="threshold_quantile"):
            TailRiskConfig(threshold_quantile=-0.1)

    def test_min_observations_zero(self):
        with pytest.raises(ValueError, match="min_observations"):
            TailRiskConfig(min_observations=0)

    def test_elevated_gte_extreme(self):
        with pytest.raises(ValueError, match="elevated_cvar_cents.*extreme_cvar_cents"):
            TailRiskConfig(elevated_cvar_cents=10000, extreme_cvar_cents=5000)

    def test_elevated_equal_extreme(self):
        with pytest.raises(ValueError, match="elevated_cvar_cents.*extreme_cvar_cents"):
            TailRiskConfig(elevated_cvar_cents=5000, extreme_cvar_cents=5000)

    def test_equity_cents_zero(self):
        with pytest.raises(ValueError, match="equity_cents"):
            TailRiskConfig(equity_cents=0)

    def test_window_days_zero(self):
        with pytest.raises(ValueError, match="window_days"):
            TailRiskConfig(window_days=0)


# ============================================================
# LiquidityConfig
# ============================================================


class TestLiquidityConfigValidation:
    def test_valid_defaults(self):
        config = LiquidityConfig()
        assert config.max_spread_pct == 0.15

    def test_max_spread_zero(self):
        with pytest.raises(ValueError, match="max_spread_pct"):
            LiquidityConfig(max_spread_pct=0.0)

    def test_scale_threshold_negative(self):
        with pytest.raises(ValueError, match="scale_threshold_pct"):
            LiquidityConfig(scale_threshold_pct=-0.01)

    def test_scale_threshold_gte_max_spread(self):
        with pytest.raises(ValueError, match="scale_threshold_pct.*max_spread_pct"):
            LiquidityConfig(scale_threshold_pct=0.20, max_spread_pct=0.15)

    def test_scale_factor_zero(self):
        with pytest.raises(ValueError, match="scale_factor"):
            LiquidityConfig(scale_factor=0.0)

    def test_scale_factor_above_one(self):
        with pytest.raises(ValueError, match="scale_factor"):
            LiquidityConfig(scale_factor=1.5)

    def test_min_depth_negative(self):
        with pytest.raises(ValueError, match="min_depth_contracts"):
            LiquidityConfig(min_depth_contracts=-1)


# ============================================================
# LimitConfig
# ============================================================


class TestLimitConfigValidation:
    def test_valid_defaults(self):
        config = LimitConfig()
        assert config.max_position_pct == 0.05

    def test_max_position_pct_zero(self):
        with pytest.raises(ValueError, match="max_position_pct"):
            LimitConfig(max_position_pct=0.0)

    def test_max_exposure_pct_above_one(self):
        with pytest.raises(ValueError, match="max_exposure_pct"):
            LimitConfig(max_exposure_pct=1.5)

    def test_max_correlation_pct_negative(self):
        with pytest.raises(ValueError, match="max_correlation_pct"):
            LimitConfig(max_correlation_pct=-0.1)

    def test_min_bankroll_reserve_negative(self):
        with pytest.raises(ValueError, match="min_bankroll_reserve_pct"):
            LimitConfig(min_bankroll_reserve_pct=-0.1)

    def test_min_bankroll_reserve_zero_is_valid(self):
        """0.0 is valid for reserve — means 'no reserve requirement'."""
        config = LimitConfig(min_bankroll_reserve_pct=0.0)
        assert config.min_bankroll_reserve_pct == 0.0


# ============================================================
# HealthConfig
# ============================================================


class TestHealthConfigValidation:
    def test_valid_defaults(self):
        config = HealthConfig()
        assert config.min_nonzero_ratio == 0.30

    def test_min_nonzero_ratio_negative(self):
        with pytest.raises(ValueError, match="min_nonzero_ratio"):
            HealthConfig(min_nonzero_ratio=-0.1)

    def test_min_nonzero_ratio_above_one(self):
        with pytest.raises(ValueError, match="min_nonzero_ratio"):
            HealthConfig(min_nonzero_ratio=1.5)

    def test_min_total_features_negative(self):
        with pytest.raises(ValueError, match="min_total_features"):
            HealthConfig(min_total_features=-1)

    def test_max_zero_ratio_negative(self):
        with pytest.raises(ValueError, match="max_zero_ratio"):
            HealthConfig(max_zero_ratio=-0.1)

    def test_boundary_values_valid(self):
        """Boundary values (0 and 1) should be valid for ratio fields."""
        config = HealthConfig(min_nonzero_ratio=0.0, max_zero_ratio=1.0, min_total_features=0)
        assert config.min_nonzero_ratio == 0.0
        assert config.max_zero_ratio == 1.0
