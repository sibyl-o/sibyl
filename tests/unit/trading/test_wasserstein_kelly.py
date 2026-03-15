"""Tests for Wasserstein-Kelly distributionally robust sizing."""

from __future__ import annotations

from sibyl.trading.wasserstein_kelly import (
    WassersteinKellyConfig,
    estimate_radius,
    wasserstein_kelly,
)


class TestWassersteinKelly:
    """Core DRO-Kelly function."""

    def test_zero_radius_equals_standard_kelly(self):
        """With no uncertainty, DRO-Kelly = standard binary Kelly."""
        f_dro = wasserstein_kelly(p=0.60, c=0.50, radius=0.0)
        # Binary Kelly for prediction markets: f* = (p - c) / (1 - c)
        f_std = (0.60 - 0.50) / (1 - 0.50)
        assert abs(f_dro - f_std) < 1e-6

    def test_large_radius_returns_zero(self):
        """When uncertainty exceeds edge, bet nothing."""
        f = wasserstein_kelly(p=0.55, c=0.50, radius=0.10)
        assert f == 0.0

    def test_moderate_radius_reduces_fraction(self):
        """DRO-Kelly < standard Kelly when radius > 0."""
        f_std = wasserstein_kelly(p=0.65, c=0.50, radius=0.0)
        f_dro = wasserstein_kelly(p=0.65, c=0.50, radius=0.05)
        assert 0 < f_dro < f_std

    def test_high_confidence_allows_larger_bets(self):
        """Crypto-like scenario: tight radius -> near-full Kelly."""
        f_dro = wasserstein_kelly(p=0.80, c=0.50, radius=0.03)
        f_std = wasserstein_kelly(p=0.80, c=0.50, radius=0.0)
        assert f_dro > 0.75 * f_std

    def test_low_confidence_conservative(self):
        """NFL-like scenario: wide radius -> small Kelly."""
        f_dro = wasserstein_kelly(p=0.58, c=0.50, radius=0.06)
        # p_worst = 0.52, f = (0.52 - 0.50) / (1 - 0.50) = 0.04
        assert f_dro < 0.05

    def test_price_near_boundary(self):
        """Extreme prices shouldn't cause numerical issues."""
        assert wasserstein_kelly(p=0.95, c=0.99, radius=0.01) == 0.0
        assert wasserstein_kelly(p=0.95, c=0.01, radius=0.01) >= 0.0

    def test_radius_clamped_to_probability(self):
        """Radius larger than p shouldn't go negative."""
        f = wasserstein_kelly(p=0.55, c=0.50, radius=0.60)
        assert f == 0.0


class TestEstimateRadius:
    """Radius estimation from model outputs."""

    def test_from_venn_abers_interval(self):
        r = estimate_radius(prob_lower=0.55, prob_upper=0.65)
        assert abs(r - 0.05) < 1e-9

    def test_from_ensemble_std(self):
        r = estimate_radius(ensemble_std=0.04)
        assert abs(r - 0.08) < 1e-9

    def test_venn_abers_preferred_over_std(self):
        r = estimate_radius(prob_lower=0.55, prob_upper=0.65, ensemble_std=0.10)
        assert abs(r - 0.05) < 1e-9

    def test_default_when_nothing_available(self):
        r = estimate_radius(default_radius=0.06)
        assert abs(r - 0.06) < 1e-9

    def test_radius_floor(self):
        r = estimate_radius(
            prob_lower=0.599,
            prob_upper=0.601,
            min_radius=0.02,
        )
        assert abs(r - 0.02) < 1e-9


class TestWassersteinKellyConfig:
    def test_defaults(self):
        cfg = WassersteinKellyConfig()
        assert cfg.enabled is False
        assert cfg.default_radius > 0
        assert cfg.min_radius >= 0

    def test_domain_defaults(self):
        cfg_crypto = WassersteinKellyConfig(default_radius=0.03)
        cfg_nfl = WassersteinKellyConfig(default_radius=0.08)
        assert cfg_crypto.default_radius < cfg_nfl.default_radius
