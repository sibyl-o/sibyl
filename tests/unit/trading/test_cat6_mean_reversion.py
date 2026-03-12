"""Tests for Category 6 mean reversion IBS filter and CUSUM logit mode.

Covers Items 6.1 (IBS filter) and 6.5 (CUSUM logit transform).
"""

from __future__ import annotations

import math

import pytest

from sibyl.monitoring.cusum_detector import CUSUMConfig, CUSUMDetector
from sibyl.trading.mean_reversion import MeanReversionConfig


class TestCUSUMLogitMode:
    """Item 6.5: CUSUM detector with logit transform."""

    def test_logit_mode_config(self):
        cfg = CUSUMConfig(use_logit=True)
        assert cfg.use_logit is True

    def test_logit_mode_default_off(self):
        cfg = CUSUMConfig()
        assert cfg.use_logit is False

    def test_logit_transform_50_cents(self):
        """50¢ → logit(0.5) = 0.0."""
        det = CUSUMDetector(CUSUMConfig(use_logit=True, threshold=100))
        det.update(50.0)
        assert det.running_mean is not None
        assert abs(det.running_mean) < 0.01

    def test_logit_transform_80_cents(self):
        """80¢ → logit(0.8) ≈ 1.386."""
        det = CUSUMDetector(CUSUMConfig(use_logit=True, threshold=100))
        det.update(80.0)
        assert det.running_mean is not None
        assert abs(det.running_mean - math.log(0.8 / 0.2)) < 0.01

    def test_logit_mode_detects_break(self):
        """Large jump in logit space should trigger detection."""
        det = CUSUMDetector(
            CUSUMConfig(
                use_logit=True,
                threshold=2.0,
                drift=0.1,
            )
        )
        # Feed stable prices at 50¢
        for _ in range(20):
            det.update(50.0)
        # Jump to 90¢ — logit(0.9) ≈ 2.197, large shift
        broke = det.update(90.0)
        assert broke is True

    def test_no_logit_mode_raw_values(self):
        """Without logit, running mean should equal raw price."""
        det = CUSUMDetector(CUSUMConfig(use_logit=False, threshold=100))
        det.update(50.0)
        assert det.running_mean == 50.0

    def test_logit_clipping_extreme(self):
        """Prices at 1¢ or 99¢ should be clipped, not cause math errors."""
        det = CUSUMDetector(CUSUMConfig(use_logit=True, threshold=100))
        det.update(1.0)  # Should clip to logit(0.01)
        assert det.running_mean is not None
        assert math.isfinite(det.running_mean)
        det.update(99.0)  # Should clip to logit(0.99)
        assert math.isfinite(det.running_mean)


class TestMeanReversionIBSConfig:
    """Item 6.1: IBS filter configuration."""

    def test_ibs_filter_default_off(self):
        cfg = MeanReversionConfig()
        assert cfg.use_ibs_filter is False
        assert cfg.ibs_threshold == 0.3

    def test_ibs_filter_enabled(self):
        cfg = MeanReversionConfig(use_ibs_filter=True, ibs_threshold=0.25)
        assert cfg.use_ibs_filter is True
        assert cfg.ibs_threshold == 0.25
