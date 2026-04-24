"""Tests for regime_sizing — the cross-strategy sleeve-size multiplier."""

from __future__ import annotations

import pytest

from sibyl.trading.regime_sizing import (
    ELEVATED_MULTIPLIER,
    STRESSED_MULTIPLIER,
    VIX_ELEVATED,
    VIX_STRESSED,
    regime_label,
    size_multiplier,
)


class TestSizeMultiplier:
    def test_normal_regime_full_size(self):
        assert size_multiplier(vix=10.0) == 1.0
        assert size_multiplier(vix=15.0) == 1.0
        assert size_multiplier(vix=24.9) == 1.0

    def test_elevated_halves(self):
        assert size_multiplier(vix=25.0) == ELEVATED_MULTIPLIER
        assert size_multiplier(vix=30.0) == ELEVATED_MULTIPLIER
        assert size_multiplier(vix=34.9) == ELEVATED_MULTIPLIER

    def test_stressed_zero(self):
        assert size_multiplier(vix=35.0) == STRESSED_MULTIPLIER
        assert size_multiplier(vix=50.0) == STRESSED_MULTIPLIER

    def test_thresholds_consistent_with_regime_label(self):
        # At VIX_ELEVATED boundary we're in 'elevated' and half-size.
        assert regime_label(VIX_ELEVATED) == "elevated"
        assert size_multiplier(VIX_ELEVATED) == ELEVATED_MULTIPLIER
        # At VIX_STRESSED boundary we're stressed + zero-size.
        assert regime_label(VIX_STRESSED) == "stressed"
        assert size_multiplier(VIX_STRESSED) == STRESSED_MULTIPLIER


class TestRegimeLabel:
    def test_all_bands(self):
        assert regime_label(10) == "complacent"
        assert regime_label(17) == "normal"
        assert regime_label(24.9) == "normal"
        assert regime_label(25) == "elevated"
        assert regime_label(30) == "elevated"
        assert regime_label(35) == "stressed"
        assert regime_label(50) == "stressed"
