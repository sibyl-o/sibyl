"""Tests for ExpiryGammaScaler -- position scaling near contract expiry."""

import pytest

from sibyl.risk.expiry_scaler import ExpiryGammaScaler, ExpiryScalerConfig


class TestExpiryScalerConfig:
    def test_defaults(self):
        cfg = ExpiryScalerConfig()
        assert cfg.min_tte_hours == 1.0
        assert cfg.ramp_start_hours == 24.0
        assert cfg.min_scale == 0.25

    def test_invalid_min_tte(self):
        with pytest.raises(ValueError, match="min_tte_hours"):
            ExpiryScalerConfig(min_tte_hours=-1)

    def test_invalid_ramp_below_min(self):
        with pytest.raises(ValueError, match="ramp_start_hours.*min_tte"):
            ExpiryScalerConfig(min_tte_hours=10, ramp_start_hours=5)

    def test_invalid_min_scale_zero(self):
        with pytest.raises(ValueError, match="min_scale"):
            ExpiryScalerConfig(min_scale=0)

    def test_invalid_min_scale_above_one(self):
        with pytest.raises(ValueError, match="min_scale"):
            ExpiryScalerConfig(min_scale=1.5)


class TestExpiryGammaScaler:
    @pytest.fixture
    def scaler(self):
        return ExpiryGammaScaler(
            ExpiryScalerConfig(
                min_tte_hours=1.0,
                ramp_start_hours=24.0,
                min_scale=0.25,
            )
        )

    def test_far_from_expiry_no_scaling(self, scaler):
        """TTE >> ramp_start: scale = 1.0."""
        assert scaler.scale(tte_hours=48.0) == 1.0
        assert scaler.scale(tte_hours=24.0) == 1.0

    def test_at_ramp_boundary(self, scaler):
        """TTE = ramp_start: scale = 1.0 (inclusive boundary)."""
        assert scaler.scale(tte_hours=24.0) == 1.0

    def test_midpoint_scaling(self, scaler):
        """TTE halfway between min and ramp: scale = midpoint."""
        scale = scaler.scale(tte_hours=12.5)
        expected = 0.25 + (1.0 - 0.25) * (12.5 - 1.0) / (24.0 - 1.0)
        assert abs(scale - expected) < 0.01

    def test_near_min_tte(self, scaler):
        """TTE just above min: scale ~= min_scale."""
        scale = scaler.scale(tte_hours=1.1)
        assert 0.25 <= scale < 0.30

    def test_below_min_tte_blocks(self, scaler):
        """TTE < min: scale = 0.0 (hard block)."""
        assert scaler.scale(tte_hours=0.5) == 0.0
        assert scaler.scale(tte_hours=0.0) == 0.0
        assert scaler.scale(tte_hours=-1.0) == 0.0

    def test_scale_quantity(self, scaler):
        """scale_quantity applies floor of 1 when scaled > 0."""
        assert scaler.scale_quantity(10, tte_hours=48.0) == 10
        assert scaler.scale_quantity(10, tte_hours=12.5) >= 1
        assert scaler.scale_quantity(10, tte_hours=0.5) == 0

    def test_none_tte_returns_one(self, scaler):
        """None TTE (unknown expiry) should not scale."""
        assert scaler.scale(tte_hours=None) == 1.0

    def test_scale_quantity_minimum_one(self, scaler):
        """Scaled quantity is at least 1 when not blocked."""
        assert scaler.scale_quantity(1, tte_hours=2.0) >= 1

    def test_default_config(self):
        """Default config should work without arguments."""
        scaler = ExpiryGammaScaler()
        assert scaler.scale(tte_hours=100.0) == 1.0
