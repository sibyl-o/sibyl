"""Tests for HAR model."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.har_model import HARModel


def _make_rv_series(n: int = 100, seed: int = 42) -> np.ndarray:
    """Synthetic daily realized volatility (positive, roughly stationary)."""
    rng = np.random.RandomState(seed)
    # AR(1) process with positive drift
    rv = np.zeros(n)
    rv[0] = 0.02
    for i in range(1, n):
        rv[i] = 0.005 + 0.7 * rv[i - 1] + 0.005 * rng.randn()
    return np.abs(rv)  # ensure positive


class TestHARModelProperties:
    """Basic property tests."""

    def test_is_fitted_false_initially(self) -> None:
        model = HARModel()
        assert model.is_fitted is False

    def test_predict_returns_nan_when_not_fitted(self) -> None:
        model = HARModel()
        result = model.predict(0.02, 0.018, 0.015)
        assert np.isnan(result)


class TestBuildFeatures:
    """Tests for _build_features static method."""

    def test_correct_shapes_for_valid_input(self) -> None:
        rv = _make_rv_series(n=50)
        X, y = HARModel._build_features(rv)
        # start index = 22, so rows = 50 - 22 = 28
        assert X.shape == (28, 4)
        assert y.shape == (28,)

    def test_first_column_is_intercept(self) -> None:
        rv = _make_rv_series(n=50)
        X, _ = HARModel._build_features(rv)
        np.testing.assert_array_equal(X[:, 0], np.ones(28))

    def test_too_short_input_returns_empty(self) -> None:
        # With < 23 elements, range(22, n) is empty or trivial
        rv = np.ones(22)
        X, y = HARModel._build_features(rv)
        assert len(X) == 0
        assert len(y) == 0

    def test_minimal_input_23_elements(self) -> None:
        rv = _make_rv_series(n=23)
        X, y = HARModel._build_features(rv)
        # range(22, 23) = [22], so 1 row
        assert X.shape == (1, 4)
        assert y.shape == (1,)

    def test_features_are_positive(self) -> None:
        rv = _make_rv_series(n=100)
        X, y = HARModel._build_features(rv)
        # rv_1d, rv_5d, rv_22d columns should all be positive since RV is positive
        assert np.all(X[:, 1:] > 0)
        assert np.all(y > 0)


class TestFit:
    """Tests for fitting the HAR model."""

    def test_fit_with_sufficient_data(self) -> None:
        model = HARModel()
        rv = _make_rv_series(n=100)
        model.fit(rv)
        assert model.is_fitted is True
        assert model._params is not None
        assert len(model._params) == 4

    def test_fit_too_few_samples(self) -> None:
        model = HARModel()
        rv = _make_rv_series(n=20)
        model.fit(rv)
        assert model.is_fitted is False

    def test_fit_exactly_30_samples(self) -> None:
        # 30 elements: _build_features yields range(22, 30) = 8 rows < 10
        # So model should NOT fit (early return on len(y) < 10)
        model = HARModel()
        rv = _make_rv_series(n=30)
        model.fit(rv)
        assert model.is_fitted is False

    def test_fit_32_samples_fits(self) -> None:
        # 32 elements: _build_features yields range(22, 32) = 10 rows = 10
        # Exactly meets the threshold
        model = HARModel()
        rv = _make_rv_series(n=32)
        model.fit(rv)
        assert model.is_fitted is True

    def test_intercept_is_positive(self) -> None:
        # Only the intercept (params[0] = alpha) is bounded positive via
        # L-BFGS-B; beta1/beta2/beta3 are regression coefficients that
        # can legitimately be negative (mean-reversion shows up as a
        # negative beta on the weekly or monthly term). Prior assertion
        # `np.all(model._params >= 1e-6)` was wrong — only params[0]
        # is bounded per the fit spec at har_model.py:73.
        model = HARModel()
        rv = _make_rv_series(n=100)
        model.fit(rv)
        assert model._params[0] >= 1e-6


class TestPredict:
    """Tests for prediction after fitting."""

    @pytest.fixture()
    def fitted_model(self) -> HARModel:
        model = HARModel()
        rv = _make_rv_series(n=100)
        model.fit(rv)
        return model

    def test_predict_returns_positive_float(self, fitted_model: HARModel) -> None:
        result = fitted_model.predict(0.02, 0.018, 0.015)
        assert isinstance(result, float)
        assert result > 0

    def test_predict_deterministic(self, fitted_model: HARModel) -> None:
        a = fitted_model.predict(0.02, 0.018, 0.015)
        b = fitted_model.predict(0.02, 0.018, 0.015)
        assert a == b

    def test_higher_rv1d_produces_higher_forecast(self, fitted_model: HARModel) -> None:
        low = fitted_model.predict(0.01, 0.015, 0.015)
        high = fitted_model.predict(0.05, 0.015, 0.015)
        assert high > low

    def test_predict_floor_at_1e10(self, fitted_model: HARModel) -> None:
        # Even with tiny inputs, floor is 1e-10
        result = fitted_model.predict(1e-15, 1e-15, 1e-15)
        assert result >= 1e-10


class TestIntegration:
    """End-to-end fit -> predict pipeline."""

    def test_fit_predict_pipeline(self) -> None:
        rv = _make_rv_series(n=200, seed=99)
        model = HARModel()
        model.fit(rv)

        # Use last values from the series for prediction
        rv_1d = rv[-1]
        rv_5d = rv[-5:].mean()
        rv_22d = rv[-22:].mean()

        forecast = model.predict(rv_1d, rv_5d, rv_22d)
        assert isinstance(forecast, float)
        assert forecast > 0
        # Forecast should be in a reasonable range for our synthetic data
        assert forecast < 1.0  # RV shouldn't be > 100%
