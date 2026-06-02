"""Tests for GARCH(1,1) volatility predictor."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.garch_vol import GARCHParams, GARCHVolPredictor

# GARCH fitting routes through the R worker when Rscript is present; R startup +
# rugarch load legitimately exceeds the global 30s pytest-timeout under a saturated
# 8-runner CI pool (recurring load-induced timeout flake). A real hang still trips at 120s.
pytestmark = pytest.mark.timeout(120)

# ---- Helpers ----


def _random_returns(n: int = 200, vol: float = 0.01, seed: int = 42) -> np.ndarray:
    """Generate synthetic returns with controlled volatility."""
    rng = np.random.default_rng(seed)
    return rng.normal(0.0, vol, size=n)


def _garch_returns(n: int = 300, seed: int = 42) -> np.ndarray:
    """Generate returns with GARCH-like clustering."""
    rng = np.random.default_rng(seed)
    omega, alpha, beta = 0.00001, 0.10, 0.85
    r = np.zeros(n)
    h = np.zeros(n)
    h[0] = omega / (1 - alpha - beta)
    for t in range(1, n):
        h[t] = omega + alpha * r[t - 1] ** 2 + beta * h[t - 1]
        r[t] = rng.normal(0, np.sqrt(h[t]))
    return r


# ---- Construction ----


class TestGARCHConstruction:
    def test_default_min_observations(self) -> None:
        pred = GARCHVolPredictor()
        assert pred._min_obs == 50

    def test_custom_min_observations(self) -> None:
        pred = GARCHVolPredictor(min_observations=100)
        assert pred._min_obs == 100

    def test_not_fitted_initially(self) -> None:
        pred = GARCHVolPredictor()
        assert not pred.is_fitted
        assert pred.params is None


# ---- Fitting ----


class TestGARCHFit:
    def test_fit_with_sufficient_data(self) -> None:
        pred = GARCHVolPredictor()
        params = pred.fit(_random_returns(200))
        assert isinstance(params, GARCHParams)
        assert params.omega > 0
        assert params.alpha >= 0
        assert params.beta >= 0

    def test_fit_insufficient_data_not_converged(self) -> None:
        pred = GARCHVolPredictor(min_observations=50)
        params = pred.fit(_random_returns(10))
        assert not params.converged
        assert not pred.is_fitted

    def test_stationarity_constraint(self) -> None:
        pred = GARCHVolPredictor()
        pred.fit(_random_returns(200))
        if pred.params is not None and pred.params.converged:
            assert pred.params.alpha + pred.params.beta < 1.0

    def test_fit_with_garch_data(self) -> None:
        """GARCH-simulated data should produce reasonable parameters."""
        pred = GARCHVolPredictor()
        params = pred.fit(_garch_returns(300))
        assert params.converged or params.alpha >= 0

    def test_fit_constant_returns(self) -> None:
        """Constant returns → near-zero variance, should not crash."""
        pred = GARCHVolPredictor()
        params = pred.fit(np.full(100, 0.001))
        # May or may not converge, but should not raise
        assert isinstance(params, GARCHParams)

    def test_fit_with_nans(self) -> None:
        """NaN returns should be filtered out."""
        r = _random_returns(200)
        r[50] = np.nan
        r[100] = np.nan
        pred = GARCHVolPredictor()
        params = pred.fit(r)
        assert isinstance(params, GARCHParams)

    def test_convergence_failure_fallback(self) -> None:
        """Very noisy data may not converge — should use fallback params."""
        pred = GARCHVolPredictor()
        # Extreme values that may cause optimization issues
        r = np.concatenate(
            [
                np.full(25, 0.0),
                np.full(25, 100.0),
                np.full(25, -100.0),
                np.full(25, 0.0),
            ]
        )
        params = pred.fit(r)
        assert isinstance(params, GARCHParams)
        # Even on failure, should have some values
        assert params.omega >= 0 or not params.converged


# ---- Prediction ----


class TestGARCHPrediction:
    def test_predict_before_fit(self) -> None:
        pred = GARCHVolPredictor()
        assert pred.predict_vol_increase() is False

    def test_predict_after_fit(self) -> None:
        pred = GARCHVolPredictor()
        pred.fit(_garch_returns(300))
        # Should return a boolean regardless
        result = pred.predict_vol_increase()
        assert isinstance(result, bool)

    def test_forecast_vol_before_fit(self) -> None:
        pred = GARCHVolPredictor()
        assert pred.forecast_vol() == 0.0

    def test_forecast_vol_after_fit(self) -> None:
        pred = GARCHVolPredictor()
        pred.fit(_random_returns(200, vol=0.01))
        vol = pred.forecast_vol()
        # Annualized vol from 1% daily ≈ 15.9%
        assert vol >= 0.0
        if pred.is_fitted:
            assert vol > 0.0

    def test_vol_increase_after_shock(self) -> None:
        """After a large return, GARCH should predict higher vol."""
        r = np.concatenate(
            [
                _random_returns(200, vol=0.005),
                np.array([0.05]),  # 5% shock
            ]
        )
        pred = GARCHVolPredictor()
        pred.fit(r)
        if pred.is_fitted:
            # After shock, next-period vol should be higher
            assert pred.predict_vol_increase() is True


# ---- Negative log-likelihood ----


class TestLogLikelihood:
    def test_invalid_params_high_penalty(self) -> None:
        r = _random_returns(100)
        # omega = 0 should return penalty
        nll = GARCHVolPredictor._neg_log_likelihood(
            np.array([0.0, 0.1, 0.8]),
            r,
        )
        assert nll == 1e10

    def test_alpha_plus_beta_ge_1_penalty(self) -> None:
        r = _random_returns(100)
        nll = GARCHVolPredictor._neg_log_likelihood(
            np.array([0.00001, 0.5, 0.6]),
            r,
        )
        assert nll == 1e10

    def test_valid_params_finite_nll(self) -> None:
        r = _random_returns(100, vol=0.01)
        nll = GARCHVolPredictor._neg_log_likelihood(
            np.array([1e-6, 0.1, 0.85]),
            r,
        )
        assert np.isfinite(nll)
        assert nll < 1e10  # Not the penalty value


# ---- Conditional variance ----


class TestConditionalVariance:
    def test_length_matches_returns(self) -> None:
        r = _random_returns(100)
        cv = GARCHVolPredictor._compute_cond_var(r, 1e-6, 0.1, 0.85)
        assert len(cv) == len(r)

    def test_all_positive(self) -> None:
        r = _random_returns(100)
        cv = GARCHVolPredictor._compute_cond_var(r, 1e-6, 0.1, 0.85)
        assert np.all(cv > 0)

    def test_responds_to_large_return(self) -> None:
        r = np.zeros(50)
        r[25] = 0.10  # 10% shock
        cv = GARCHVolPredictor._compute_cond_var(r, 1e-6, 0.1, 0.85)
        # Variance should spike after the shock
        assert cv[26] > cv[24]


# ---- rugarch via R worker (roadmap Thread C) ----


class _FakeBridge:
    """Stand-in for RBridge.fit_garch — no R/rugarch needed to test the
    Python integration (success mapping + fallback)."""

    def __init__(self, result=None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.calls = 0

    def fit_garch(self, returns):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._result


class TestGARCHRBridge:
    def test_uses_rugarch_result_when_present(self) -> None:
        bridge = _FakeBridge(
            result={
                "omega": 1.2e-5,
                "alpha": 0.08,
                "beta": 0.90,
                "log_likelihood": 123.4,
                "converged": True,
            }
        )
        pred = GARCHVolPredictor()
        params = pred.fit(_garch_returns(300), rbridge=bridge)
        assert bridge.calls == 1
        # Coefficients come straight from the (fake) rugarch fit.
        assert params.omega == 1.2e-5
        assert params.alpha == 0.08
        assert params.beta == 0.90
        assert params.log_likelihood == 123.4
        assert params.converged is True
        # Downstream machinery still works off the R-supplied coefficients.
        assert pred.is_fitted
        assert pred.forecast_vol() >= 0.0

    def test_falls_back_to_scipy_when_worker_raises(self) -> None:
        bridge = _FakeBridge(exc=RuntimeError("R worker died / rugarch missing"))
        pred = GARCHVolPredictor()
        params = pred.fit(_garch_returns(300), rbridge=bridge)
        assert bridge.calls == 1
        # Did NOT crash — fell through to the scipy fit and produced params.
        assert isinstance(params, GARCHParams)
        assert pred.params is params

    def test_falls_back_when_result_malformed(self) -> None:
        bridge = _FakeBridge(result={"omega": "not-a-number"})
        pred = GARCHVolPredictor()
        params = pred.fit(_garch_returns(300), rbridge=bridge)
        assert isinstance(params, GARCHParams)

    def test_falls_back_when_not_converged(self) -> None:
        bridge = _FakeBridge(
            result={
                "omega": 1e-5,
                "alpha": 0.1,
                "beta": 0.85,
                "log_likelihood": 1.0,
                "converged": False,
            }
        )
        pred = GARCHVolPredictor()
        # Non-converged R fit is rejected → scipy path runs and converges.
        params = pred.fit(_garch_returns(300), rbridge=bridge)
        assert isinstance(params, GARCHParams)

    def test_none_bridge_uses_scipy_unchanged(self) -> None:
        # Default rbridge=None must reproduce the pre-Thread-C behavior.
        pred_a = GARCHVolPredictor()
        pred_b = GARCHVolPredictor()
        data = _garch_returns(300)
        pa = pred_a.fit(data)
        pb = pred_b.fit(data, rbridge=None)
        assert pa.omega == pb.omega
        assert pa.alpha == pb.alpha
        assert pa.beta == pb.beta
