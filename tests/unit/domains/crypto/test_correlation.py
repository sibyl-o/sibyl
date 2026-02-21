"""Tests for EWMA cross-asset correlation tracker and directional scaling."""

from __future__ import annotations

import random

from sibyl.domains.crypto.correlation import EWMACorrelationTracker


class TestEWMACorrelationTracker:
    """Unit tests for the EWMA correlation tracker."""

    def test_warmup_returns_none(self) -> None:
        """Correlation is None before min_warmup observations."""
        tracker = EWMACorrelationTracker()
        for i in range(19):
            tracker.update(0.01 * (i + 1), 0.02 * (i + 1))
        assert not tracker.is_warmed_up
        assert tracker.correlation is None

    def test_warmup_threshold(self) -> None:
        """Correlation becomes available at exactly min_warmup observations."""
        tracker = EWMACorrelationTracker()
        for i in range(20):
            tracker.update(0.01, 0.02)
        assert tracker.is_warmed_up
        assert tracker.correlation is not None

    def test_perfect_positive_correlation(self) -> None:
        """Perfectly correlated returns → correlation ≈ 1.0."""
        tracker = EWMACorrelationTracker()
        rng = random.Random(42)
        for _ in range(100):
            r = rng.gauss(0, 0.02)
            tracker.update(r, r)  # identical returns
        corr = tracker.correlation
        assert corr is not None
        assert corr > 0.99

    def test_perfect_negative_correlation(self) -> None:
        """Perfectly anti-correlated returns → correlation ≈ -1.0."""
        tracker = EWMACorrelationTracker()
        rng = random.Random(42)
        for _ in range(100):
            r = rng.gauss(0, 0.02)
            tracker.update(r, -r)  # opposite returns
        corr = tracker.correlation
        assert corr is not None
        assert corr < -0.99

    def test_uncorrelated_returns(self) -> None:
        """Independent random returns → correlation near 0."""
        tracker = EWMACorrelationTracker()
        rng = random.Random(123)
        for _ in range(500):
            r1 = rng.gauss(0, 0.02)
            r2 = rng.gauss(0, 0.02)
            tracker.update(r1, r2)
        corr = tracker.correlation
        assert corr is not None
        assert abs(corr) < 0.3  # generous bound for finite sample

    def test_ewma_decay_weights_recent(self) -> None:
        """EWMA with λ=0.94 responds to regime changes.

        After 100 observations of positive correlation, feed 50 observations
        of negative correlation. The tracker should shift toward negative.
        """
        tracker = EWMACorrelationTracker()
        rng = random.Random(42)

        # Phase 1: positive correlation
        for _ in range(100):
            r = rng.gauss(0, 0.02)
            tracker.update(r, r * 0.9 + rng.gauss(0, 0.002))
        corr_pos = tracker.correlation
        assert corr_pos is not None
        assert corr_pos > 0.8

        # Phase 2: negative correlation
        for _ in range(50):
            r = rng.gauss(0, 0.02)
            tracker.update(r, -r * 0.9 + rng.gauss(0, 0.002))
        corr_neg = tracker.correlation
        assert corr_neg is not None
        assert corr_neg < corr_pos  # shifted toward negative

    def test_correlation_bounds(self) -> None:
        """Correlation is always clamped to [-1, 1]."""
        tracker = EWMACorrelationTracker()
        rng = random.Random(99)
        for _ in range(50):
            # Use extreme returns to stress numerical stability
            r1 = rng.gauss(0, 0.5)
            r2 = rng.gauss(0, 0.5)
            tracker.update(r1, r2)
        corr = tracker.correlation
        assert corr is not None
        assert -1.0 <= corr <= 1.0

    def test_zero_variance_returns_none(self) -> None:
        """Zero-variance returns (constant) → correlation is None (denom ≈ 0)."""
        tracker = EWMACorrelationTracker()
        for _ in range(30):
            tracker.update(0.0, 0.0)
        assert tracker.correlation is None

    def test_custom_decay(self) -> None:
        """Custom decay factor is respected."""
        tracker = EWMACorrelationTracker(decay=0.80)
        rng = random.Random(42)
        for _ in range(50):
            r = rng.gauss(0, 0.02)
            tracker.update(r, r)
        assert tracker.correlation is not None
        assert tracker.correlation > 0.95


class TestDirectionalCorrelationScaling:
    """Test correlation scaling in DirectionalStrategy._compute_quantity().

    _compute_quantity signature: (model_prob, price_cents, meta_prob, group,
    realized_vol, full_output, prob_lower, prob_upper).
    """

    def test_correlation_below_threshold_no_scaling(self) -> None:
        """Correlation ≤ 0.85 does not reduce Kelly sizing."""
        from sibyl.domains.registry import DomainRegistry
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            correlation_scale_threshold=0.85,
            bankroll_cents=1_000_000,
            max_contracts_per_signal=10_000,
        )
        strategy = DirectionalStrategy(config=config, registry=DomainRegistry())

        qty = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={"cross_asset_correlation": 0.80},
        )
        qty_no_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={},
        )
        assert qty == qty_no_corr

    def test_high_correlation_reduces_kelly(self) -> None:
        """Correlation > 0.85 reduces Kelly sizing."""
        from sibyl.domains.registry import DomainRegistry
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            correlation_scale_threshold=0.85,
            bankroll_cents=1_000_000,
            max_contracts_per_signal=10_000,
        )
        strategy = DirectionalStrategy(config=config, registry=DomainRegistry())

        qty_no_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={},
        )
        qty_high_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={"cross_asset_correlation": 0.95},
        )
        assert qty_no_corr > 0
        assert qty_high_corr < qty_no_corr

    def test_negative_correlation_also_scales(self) -> None:
        """Strong negative correlation (< -0.85) also triggers scaling."""
        from sibyl.domains.registry import DomainRegistry
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            correlation_scale_threshold=0.85,
            bankroll_cents=1_000_000,
            max_contracts_per_signal=10_000,
        )
        strategy = DirectionalStrategy(config=config, registry=DomainRegistry())

        qty_no_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={},
        )
        qty_neg_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={"cross_asset_correlation": -0.95},
        )
        assert qty_no_corr > 0
        assert qty_neg_corr < qty_no_corr

    def test_correlation_at_1_applies_min_scale(self) -> None:
        """Correlation = 1.0 applies the minimum scale factor (0.3)."""
        from sibyl.domains.registry import DomainRegistry
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            correlation_scale_threshold=0.85,
            correlation_min_scale=0.3,
            bankroll_cents=1_000_000,
            max_contracts_per_signal=10_000,
        )
        strategy = DirectionalStrategy(config=config, registry=DomainRegistry())

        qty_no_corr = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={},
        )
        qty_corr_1 = strategy._compute_quantity(
            model_prob=0.60,
            price_cents=40,
            meta_prob=0.8,
            full_output={"cross_asset_correlation": 1.0},
        )
        # With min_scale=0.3, qty should be roughly 30% of unscaled
        assert qty_no_corr > 0
        ratio = qty_corr_1 / qty_no_corr
        assert ratio <= 0.40  # generous for integer rounding
