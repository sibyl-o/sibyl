"""Tests for Category 13 mean reversion extensions."""

from __future__ import annotations

import pytest

from sibyl.trading.mean_reversion import MeanReversionConfig


class TestIntraStopConfig:
    def test_default_disabled(self):
        cfg = MeanReversionConfig()
        assert cfg.intraday_stop_multiplier == 0.0

    def test_enabled(self):
        cfg = MeanReversionConfig(intraday_stop_multiplier=3.0)
        assert cfg.intraday_stop_multiplier == 3.0
