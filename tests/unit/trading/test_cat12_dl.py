"""Tests for Category 12 deep learning & model architecture additions.

Covers Items 12.4 (HAR-QLIKE model).
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.har_model import HARModel


class TestHARModel:
    """Item 12.4: HAR-QLIKE realized volatility forecasting."""

    def test_fit_and_predict(self):
        rng = np.random.default_rng(42)
        # Simulate RV series with HAR structure
        n = 200
        rv = np.abs(rng.normal(0.02, 0.01, n))
        model = HARModel()
        model.fit(rv)
        assert model.is_fitted
        forecast = model.predict(rv[-1], rv[-5:].mean(), rv[-22:].mean())
        assert forecast > 0
        assert math.isfinite(forecast)

    def test_unfitted_returns_nan(self):
        model = HARModel()
        assert not model.is_fitted
        assert math.isnan(model.predict(0.02, 0.02, 0.02))

    def test_insufficient_data(self):
        model = HARModel()
        model.fit(np.array([0.01, 0.02, 0.03]))  # Too short
        assert not model.is_fitted

    def test_forecast_reasonable_magnitude(self):
        rng = np.random.default_rng(42)
        rv = np.abs(rng.normal(0.02, 0.005, 200))
        model = HARModel()
        model.fit(rv)
        forecast = model.predict(0.02, 0.02, 0.02)
        # Forecast should be in reasonable range
        assert 0.001 < forecast < 0.1

    def test_higher_recent_rv_higher_forecast(self):
        rng = np.random.default_rng(42)
        rv = np.abs(rng.normal(0.02, 0.005, 200))
        model = HARModel()
        model.fit(rv)
        low = model.predict(0.01, 0.01, 0.01)
        high = model.predict(0.05, 0.05, 0.05)
        assert high > low
