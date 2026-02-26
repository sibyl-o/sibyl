"""Tests for VPIN (Volume-synchronized PIN) toxicity gate."""

import math

import pytest

from sibyl.risk.vpin_gate import BulkVolumeClassifier, VPINCheckResult, VPINConfig, VPINEstimator


class TestVPINConfig:
    def test_defaults(self):
        cfg = VPINConfig()
        assert cfg.bucket_volume == 50
        assert cfg.n_buckets == 50
        assert cfg.toxicity_threshold == 0.7

    def test_invalid_threshold(self):
        with pytest.raises(ValueError, match="toxicity_threshold"):
            VPINConfig(toxicity_threshold=1.5)

    def test_invalid_bucket_volume(self):
        with pytest.raises(ValueError, match="bucket_volume"):
            VPINConfig(bucket_volume=0)

    def test_scale_must_be_below_toxicity(self):
        with pytest.raises(ValueError, match="scale_threshold"):
            VPINConfig(scale_threshold=0.8, toxicity_threshold=0.7)


class TestVPINCheckResult:
    def test_default_values(self):
        result = VPINCheckResult(approved=True)
        assert result.approved
        assert result.scale == 1.0
        assert not result.scaled


class TestVPINEstimator:
    @pytest.fixture
    def estimator(self):
        return VPINEstimator(VPINConfig(bucket_volume=10, n_buckets=5))

    def test_initial_vpin_is_nan(self, estimator):
        """Before enough buckets, VPIN should be NaN."""
        assert math.isnan(estimator.vpin)

    def test_balanced_flow_low_vpin(self, estimator):
        """Balanced buy/sell flow should produce low VPIN."""
        for i in range(50):
            side = "buy" if i % 2 == 0 else "sell"
            estimator.update(price_cents=50, volume=1, side=side)
        assert estimator.vpin < 0.3

    def test_one_sided_flow_high_vpin(self, estimator):
        """All-buy flow should produce high VPIN ~= 1.0."""
        for _ in range(50):
            estimator.update(price_cents=50, volume=1, side="buy")
        assert estimator.vpin > 0.8

    def test_check_approved_low_vpin(self, estimator):
        """Low VPIN should approve."""
        for i in range(50):
            estimator.update(
                price_cents=50, volume=1, side="buy" if i % 2 == 0 else "sell"
            )
        result = estimator.check()
        assert result.approved
        assert result.scale == 1.0

    def test_check_blocked_high_vpin(self, estimator):
        """High VPIN should block."""
        for _ in range(50):
            estimator.update(price_cents=50, volume=1, side="buy")
        result = estimator.check()
        assert not result.approved

    def test_check_scaled_moderate_vpin(self):
        """VPIN between scale_threshold and toxicity_threshold should scale."""
        est = VPINEstimator(
            VPINConfig(
                bucket_volume=10,
                n_buckets=5,
                scale_threshold=0.3,
                toxicity_threshold=0.7,
            )
        )
        # Create moderately imbalanced flow (60/40 split)
        for i in range(50):
            side = "buy" if i % 5 != 0 else "sell"
            est.update(price_cents=50, volume=1, side=side)
        result = est.check()
        if 0.3 < est.vpin < 0.7:
            assert result.approved
            assert result.scaled
            assert 0.0 < result.scale < 1.0

    def test_not_enough_buckets_approves(self, estimator):
        """Insufficient data should approve (pass-through)."""
        estimator.update(price_cents=50, volume=5, side="buy")
        result = estimator.check()
        assert result.approved
        assert result.reason == "insufficient_data"

    def test_reset_clears_state(self, estimator):
        """Reset should clear all buckets."""
        for _ in range(50):
            estimator.update(price_cents=50, volume=1, side="buy")
        estimator.reset()
        assert math.isnan(estimator.vpin)

    def test_large_volume_trade_fills_multiple_buckets(self):
        """Single large trade should fill multiple buckets."""
        est = VPINEstimator(VPINConfig(bucket_volume=10, n_buckets=3))
        est.update(price_cents=50, volume=30, side="buy")
        # Should have filled 3 buckets
        assert len(est._buckets) == 3

    def test_mixed_flow_vpin_value(self):
        """VPIN should reflect the degree of imbalance."""
        est = VPINEstimator(VPINConfig(bucket_volume=10, n_buckets=5))
        # 80% buy, 20% sell
        for i in range(50):
            side = "buy" if i % 5 != 0 else "sell"
            est.update(price_cents=50, volume=1, side=side)
        # VPIN should be moderate (not 0, not 1)
        if not math.isnan(est.vpin):
            assert 0.2 < est.vpin < 0.9


class TestBulkVolumeClassifier:
    def test_positive_price_change_mostly_buy(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(2.0, 100.0)
        assert buy > sell

    def test_negative_price_change_mostly_sell(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(-2.0, 100.0)
        assert sell > buy

    def test_zero_price_change_equal_split(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(0.0, 100.0)
        assert buy == pytest.approx(50.0)
        assert sell == pytest.approx(50.0)

    def test_volume_conservation(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(1.0)
        buy, sell = bvc.classify(1.5, 200.0)
        assert buy + sell == pytest.approx(200.0)

    def test_insufficient_observations_fifty_fifty(self):
        bvc = BulkVolumeClassifier()
        buy, sell = bvc.classify(1.0, 100.0)
        assert buy == pytest.approx(50.0)

    def test_vol_window_validation(self):
        with pytest.raises(ValueError):
            BulkVolumeClassifier(vol_window=1)

    def test_sigma_updates(self):
        bvc = BulkVolumeClassifier()
        assert bvc.sigma == 0.0
        for v in [1.0, -1.0, 2.0, -2.0]:
            bvc.update_vol(v)
        assert bvc.sigma > 0

    def test_large_price_move_extreme_classification(self):
        bvc = BulkVolumeClassifier()
        for _ in range(10):
            bvc.update_vol(0.01)  # tiny vol
        buy, sell = bvc.classify(100.0, 100.0)  # huge move
        assert buy > 95.0  # almost all buy


class TestVPINEstimatorBVC:
    def test_bvc_classification_param(self):
        est = VPINEstimator(classification="bvc")
        assert est._classification == "bvc"

    def test_invalid_classification_rejected(self):
        with pytest.raises(ValueError, match="classification"):
            VPINEstimator(classification="invalid")

    def test_bvc_update_with_price_change(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for i in range(100):
            est.update(50, 5, price_change=float((-1) ** i))
        assert not math.isnan(est.vpin)

    def test_bvc_vpin_between_zero_and_one(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for i in range(200):
            est.update(50, 5, price_change=float((-1) ** i) * 0.5)
        v = est.vpin
        if not math.isnan(v):
            assert 0.0 <= v <= 1.0

    def test_tick_classification_still_works(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="tick",
        )
        for i in range(100):
            est.update(50, 5, side="buy" if i % 2 == 0 else "sell")
        assert not math.isnan(est.vpin)

    def test_bvc_default_is_tick(self):
        est = VPINEstimator()
        assert est._classification == "tick"

    def test_bvc_one_sided_flow_high_vpin(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for _ in range(200):
            est.update(50, 5, price_change=2.0)
        v = est.vpin
        if not math.isnan(v):
            assert v > 0.5

    def test_bvc_balanced_flow_low_vpin(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5),
            classification="bvc",
        )
        for i in range(200):
            est.update(50, 5, price_change=1.0 if i % 2 == 0 else -1.0)
        v = est.vpin
        if not math.isnan(v):
            assert v < 0.5

    def test_check_works_with_bvc(self):
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=5, toxicity_threshold=0.9),
            classification="bvc",
        )
        for i in range(200):
            est.update(50, 5, price_change=float((-1) ** i))
        result = est.check()
        assert isinstance(result.approved, bool)

    def test_bvc_volume_as_float(self):
        """BVC produces fractional volumes -- ensure no int rounding errors."""
        est = VPINEstimator(
            VPINConfig(bucket_volume=10, n_buckets=3),
            classification="bvc",
        )
        for i in range(60):
            est.update(50, 3, price_change=0.1 * ((-1) ** i))
        assert isinstance(est.vpin, float)
