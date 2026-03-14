"""Tests for VIX-damped Kelly criterion sizing."""

from __future__ import annotations

import pytest

from sibyl.trading.kelly_vix import (
    KellyVIXConfig,
    KellyVIXResult,
    KellyVIXSizer,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sizer() -> KellyVIXSizer:
    return KellyVIXSizer()


@pytest.fixture
def custom_sizer() -> KellyVIXSizer:
    config = KellyVIXConfig(
        vix_calm=12.0,
        vix_panic=40.0,
        kelly_floor=0.02,
        kelly_cap=0.20,
        blend_weight=0.7,
    )
    return KellyVIXSizer(config=config)


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = KellyVIXConfig()
        assert cfg.vix_calm == 15.0
        assert cfg.vix_panic == 35.0
        assert cfg.kelly_floor == 0.05
        assert cfg.kelly_cap == 0.25
        assert cfg.blend_weight == 0.5

    def test_custom(self) -> None:
        cfg = KellyVIXConfig(
            vix_calm=10.0,
            vix_panic=50.0,
            kelly_floor=0.01,
            kelly_cap=0.30,
            blend_weight=0.8,
        )
        assert cfg.vix_calm == 10.0
        assert cfg.vix_panic == 50.0
        assert cfg.kelly_floor == 0.01
        assert cfg.kelly_cap == 0.30
        assert cfg.blend_weight == 0.8

    def test_frozen(self) -> None:
        cfg = KellyVIXConfig()
        with pytest.raises(AttributeError):
            cfg.vix_calm = 20.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result tests
# ---------------------------------------------------------------------------


class TestResult:
    def test_mutable(self) -> None:
        result = KellyVIXResult(
            raw_kelly=0.10,
            vix_scale=0.8,
            adjusted_kelly=0.08,
            blended_kelly=0.09,
            vix_level=20.0,
            regime="elevated",
        )
        result.blended_kelly = 0.07
        assert result.blended_kelly == 0.07


# ---------------------------------------------------------------------------
# compute tests
# ---------------------------------------------------------------------------


class TestCompute:
    def test_calm_vix_full_kelly(self, sizer: KellyVIXSizer) -> None:
        """VIX below calm threshold: no damping, full Kelly preserved."""
        result = sizer.compute(edge=0.10, odds=2.0, vix_level=10.0)
        assert result.vix_scale == 1.0
        assert result.regime == "calm"
        # raw_kelly = 0.10 / (2.0 - 1.0) = 0.10
        assert result.raw_kelly == pytest.approx(0.10)
        # adjusted = raw * 1.0 = 0.10, blended = 0.5*0.10 + 0.5*0.10 = 0.10
        assert result.blended_kelly == pytest.approx(0.10)

    def test_panic_vix_reduced_kelly(self, sizer: KellyVIXSizer) -> None:
        """VIX above panic threshold: maximum damping."""
        result = sizer.compute(edge=0.10, odds=2.0, vix_level=50.0)
        assert result.vix_scale == 0.2
        assert result.regime == "panic"
        # adjusted = max(0.10 * 0.2, 0.05) = max(0.02, 0.05) = 0.05
        assert result.adjusted_kelly == pytest.approx(0.05)
        # blended = 0.5*0.05 + 0.5*0.10 = 0.075
        assert result.blended_kelly == pytest.approx(0.075)

    def test_elevated_vix_moderate(self, sizer: KellyVIXSizer) -> None:
        """VIX at midpoint: moderate damping."""
        result = sizer.compute(edge=0.10, odds=2.0, vix_level=25.0)
        assert result.regime == "elevated"
        # vix_scale = 1 - (25-15)/(35-15) = 1 - 0.5 = 0.5
        assert result.vix_scale == pytest.approx(0.5)
        assert result.blended_kelly > 0.0
        assert result.blended_kelly < result.raw_kelly


# ---------------------------------------------------------------------------
# compute_kelly tests
# ---------------------------------------------------------------------------


class TestComputeKelly:
    def test_positive_edge(self, sizer: KellyVIXSizer) -> None:
        # edge=0.10, odds=2.0 → 0.10 / 1.0 = 0.10
        assert sizer.compute_kelly(0.10, 2.0) == pytest.approx(0.10)

    def test_negative_edge_returns_zero(self, sizer: KellyVIXSizer) -> None:
        assert sizer.compute_kelly(-0.05, 2.0) == 0.0

    def test_large_edge_capped(self, sizer: KellyVIXSizer) -> None:
        # edge=0.80, odds=1.5 → raw = 0.80/0.5 = 1.6 → capped at 0.25
        assert sizer.compute_kelly(0.80, 1.5) == pytest.approx(0.25)

    def test_zero_odds(self, sizer: KellyVIXSizer) -> None:
        # odds <= 1.0 → 0 (no profit possible)
        assert sizer.compute_kelly(0.10, 0.0) == 0.0

    def test_odds_equal_one(self, sizer: KellyVIXSizer) -> None:
        # odds = 1.0 → no profit, returns 0
        assert sizer.compute_kelly(0.10, 1.0) == 0.0


# ---------------------------------------------------------------------------
# compute_vix_scale tests
# ---------------------------------------------------------------------------


class TestComputeVixScale:
    def test_below_calm(self, sizer: KellyVIXSizer) -> None:
        assert sizer.compute_vix_scale(10.0) == 1.0

    def test_above_panic(self, sizer: KellyVIXSizer) -> None:
        assert sizer.compute_vix_scale(50.0) == 0.2

    def test_midpoint(self, sizer: KellyVIXSizer) -> None:
        # vix=25, calm=15, panic=35 → 1 - (25-15)/(35-15) = 0.5
        assert sizer.compute_vix_scale(25.0) == pytest.approx(0.5)

    def test_at_calm_boundary(self, sizer: KellyVIXSizer) -> None:
        assert sizer.compute_vix_scale(15.0) == pytest.approx(1.0)

    def test_at_panic_boundary(self, sizer: KellyVIXSizer) -> None:
        assert sizer.compute_vix_scale(35.0) == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# classify_regime tests
# ---------------------------------------------------------------------------


class TestClassifyRegime:
    def test_calm(self, sizer: KellyVIXSizer) -> None:
        assert sizer.classify_regime(10.0) == "calm"

    def test_elevated(self, sizer: KellyVIXSizer) -> None:
        assert sizer.classify_regime(25.0) == "elevated"

    def test_panic(self, sizer: KellyVIXSizer) -> None:
        assert sizer.classify_regime(40.0) == "panic"

    def test_boundary_calm(self, sizer: KellyVIXSizer) -> None:
        # Exactly at vix_calm boundary: >= calm, not > panic → "elevated"
        assert sizer.classify_regime(15.0) == "elevated"

    def test_boundary_panic(self, sizer: KellyVIXSizer) -> None:
        # Exactly at vix_panic boundary: not < calm, not > panic → "elevated"
        assert sizer.classify_regime(35.0) == "elevated"


# ---------------------------------------------------------------------------
# extract_features tests
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_correct_keys(self, sizer: KellyVIXSizer) -> None:
        features = sizer.extract_features(0.10, 2.0, 20.0)
        expected_keys = {
            "raw_kelly",
            "vix_scale",
            "adjusted_kelly",
            "blended_kelly",
            "vix_level",
            "regime_calm",
            "regime_elevated",
            "regime_panic",
        }
        assert set(features.keys()) == expected_keys

    def test_regime_one_hot(self, sizer: KellyVIXSizer) -> None:
        features = sizer.extract_features(0.10, 2.0, 10.0)
        assert features["regime_calm"] == 1.0
        assert features["regime_elevated"] == 0.0
        assert features["regime_panic"] == 0.0


# ---------------------------------------------------------------------------
# Edge case tests
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_zero_vix(self, sizer: KellyVIXSizer) -> None:
        result = sizer.compute(edge=0.10, odds=2.0, vix_level=0.0)
        assert result.vix_scale == 1.0
        assert result.regime == "calm"

    def test_negative_edge(self, sizer: KellyVIXSizer) -> None:
        result = sizer.compute(edge=-0.05, odds=2.0, vix_level=20.0)
        assert result.raw_kelly == 0.0
        assert result.adjusted_kelly == 0.0
        assert result.blended_kelly == 0.0

    def test_edge_zero(self, sizer: KellyVIXSizer) -> None:
        result = sizer.compute(edge=0.0, odds=2.0, vix_level=20.0)
        assert result.raw_kelly == 0.0
        assert result.blended_kelly == 0.0

    def test_very_high_vix(self, sizer: KellyVIXSizer) -> None:
        result = sizer.compute(edge=0.10, odds=2.0, vix_level=80.0)
        assert result.vix_scale == 0.2
        assert result.regime == "panic"
        # Even with extreme VIX, blended kelly should respect floor
        assert result.blended_kelly >= sizer._config.kelly_floor
