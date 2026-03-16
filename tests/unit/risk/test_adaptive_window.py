"""Tests for AdaptiveWindowSelector."""

from __future__ import annotations

import pytest

from sibyl.risk.adaptive_window import (
    AdaptiveWindowConfig,
    AdaptiveWindowSelector,
    WindowRecommendation,
)


class TestAdaptiveWindowConfig:
    """Validation tests for AdaptiveWindowConfig."""

    def test_defaults(self):
        cfg = AdaptiveWindowConfig()
        assert cfg.base_window == 60
        assert cfg.min_window == 20
        assert cfg.max_window == 200

    def test_min_window_too_small(self):
        with pytest.raises(ValueError, match="min_window"):
            AdaptiveWindowConfig(min_window=0)

    def test_max_lt_min(self):
        with pytest.raises(ValueError, match="max_window"):
            AdaptiveWindowConfig(min_window=50, max_window=30)

    def test_base_out_of_range(self):
        with pytest.raises(ValueError, match="base_window"):
            AdaptiveWindowConfig(base_window=10, min_window=20, max_window=200)

    def test_vol_thresholds_invalid(self):
        with pytest.raises(ValueError, match="vol thresholds"):
            AdaptiveWindowConfig(vol_low_threshold=0.8, vol_high_threshold=0.3)

    def test_staleness_halflife_zero(self):
        with pytest.raises(ValueError, match="staleness_halflife_days"):
            AdaptiveWindowConfig(staleness_halflife_days=0)


class TestWindowRecommendation:
    """WindowRecommendation is frozen."""

    def test_frozen(self):
        rec = WindowRecommendation(
            window_size=60,
            base_window=60,
            regime_mult=1.0,
            vol_mult=1.0,
            staleness_mult=1.0,
            composite_mult=1.0,
            reason="test",
        )
        with pytest.raises(AttributeError):
            rec.window_size = 100  # type: ignore[misc]


class TestAdaptiveWindowSelector:
    """Core selector logic tests."""

    def test_no_adjustments_returns_base(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend()
        assert rec.window_size == 60
        assert rec.regime_mult == 1.0
        assert rec.vol_mult == 1.0
        assert rec.staleness_mult == 1.0
        assert rec.composite_mult == 1.0
        assert "base_window" in rec.reason

    # -- Regime multiplier tests --

    def test_bull_regime_expands(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="bull")
        assert rec.regime_mult == 1.5
        assert rec.window_size == 90  # 60 * 1.5

    def test_neutral_regime_expands(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="neutral")
        assert rec.regime_mult == 1.5

    def test_stable_regime_expands(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="stable")
        assert rec.regime_mult == 1.5

    def test_bear_regime_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="bear")
        assert rec.regime_mult == 0.6
        assert rec.window_size == 36  # 60 * 0.6

    def test_crisis_regime_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="crisis")
        assert rec.regime_mult == 0.6

    def test_transition_regime_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="transition")
        assert rec.regime_mult == 0.6

    def test_unknown_regime_no_effect(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="sideways")
        assert rec.regime_mult == 1.0
        assert rec.window_size == 60

    def test_regime_disabled(self):
        cfg = AdaptiveWindowConfig(regime_enabled=False)
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(regime="bear")
        assert rec.regime_mult == 1.0

    def test_regime_case_insensitive(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="BULL")
        assert rec.regime_mult == 1.5

    # -- Volatility multiplier tests --

    def test_low_vol_expands(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(vol_percentile=0.10)
        assert rec.vol_mult == 1.3
        assert rec.window_size == 78  # 60 * 1.3

    def test_high_vol_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(vol_percentile=0.90)
        assert rec.vol_mult == 0.7
        assert rec.window_size == 42  # 60 * 0.7

    def test_mid_vol_no_effect(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(vol_percentile=0.50)
        assert rec.vol_mult == 1.0

    def test_vol_at_low_threshold_expands(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(vol_percentile=0.33)
        assert rec.vol_mult == 1.3

    def test_vol_at_high_threshold_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(vol_percentile=0.67)
        assert rec.vol_mult == 0.7

    def test_vol_disabled(self):
        cfg = AdaptiveWindowConfig(vol_scaling_enabled=False)
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(vol_percentile=0.05)
        assert rec.vol_mult == 1.0

    # -- Staleness multiplier tests --

    def test_fresh_data_no_effect(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(data_age_days=0.0)
        assert rec.staleness_mult == 1.0

    def test_stale_data_contracts(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(data_age_days=30.0)
        # At halflife: exp(-1*ln2) = 0.5
        assert abs(rec.staleness_mult - 0.5) < 0.01

    def test_very_stale_data_clamped(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(data_age_days=365.0)
        assert rec.staleness_mult == 0.5  # clamped floor

    def test_staleness_disabled(self):
        cfg = AdaptiveWindowConfig(staleness_enabled=False)
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(data_age_days=100.0)
        assert rec.staleness_mult == 1.0

    # -- Composite + clamping tests --

    def test_composite_multiplier(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="bull", vol_percentile=0.10)
        assert abs(rec.composite_mult - 1.5 * 1.3) < 0.01
        assert rec.window_size == min(200, round(60 * 1.5 * 1.3))

    def test_clamped_to_max(self):
        cfg = AdaptiveWindowConfig(base_window=100, max_window=120)
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(regime="bull")  # 100 * 1.5 = 150 > 120
        assert rec.window_size == 120

    def test_clamped_to_min(self):
        cfg = AdaptiveWindowConfig(base_window=30, min_window=20)
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(regime="bear", vol_percentile=0.90)
        # 30 * 0.6 * 0.7 = 12.6 → clamp to 20
        assert rec.window_size == 20

    def test_all_three_signals(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="bear", vol_percentile=0.90, data_age_days=15.0)
        # 0.6 * 0.7 * ~0.707 ≈ 0.297 → 60 * 0.297 ≈ 18 → clamp to 20
        assert rec.window_size == 20
        assert rec.regime_mult == 0.6
        assert rec.vol_mult == 0.7
        assert rec.staleness_mult < 1.0

    def test_reason_contains_adjustments(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(regime="bull", vol_percentile=0.10)
        assert "regime=bull" in rec.reason
        assert "vol_pct=0.10" in rec.reason

    def test_custom_config(self):
        cfg = AdaptiveWindowConfig(
            base_window=100,
            min_window=50,
            max_window=300,
            stable_regime_mult=2.0,
            transition_regime_mult=0.5,
        )
        sel = AdaptiveWindowSelector(cfg)
        rec = sel.recommend(regime="bull")
        assert rec.window_size == 200  # 100 * 2.0

    def test_negative_data_age_no_effect(self):
        sel = AdaptiveWindowSelector()
        rec = sel.recommend(data_age_days=-1.0)
        assert rec.staleness_mult == 1.0
