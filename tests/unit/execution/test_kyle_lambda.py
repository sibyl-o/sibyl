"""Tests for Kyle's Lambda market impact estimator."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.execution.kyle_lambda import KyleLambda, KyleLambdaConfig


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def default_estimator() -> KyleLambda:
    """Estimator with default config."""
    return KyleLambda()


@pytest.fixture()
def small_window() -> KyleLambda:
    """Estimator with a small window for ring-buffer tests."""
    return KyleLambda(KyleLambdaConfig(window=5, min_observations=3))


# ---------------------------------------------------------------------------
# Estimate: recovers known lambda
# ---------------------------------------------------------------------------


class TestRecoverKnownLambda:
    """OLS should recover the true lambda from synthetic data."""

    def test_exact_linear_relationship(self) -> None:
        """Dp = 2.0 * V (no noise, no intercept) => lambda ~ 2.0."""
        est = KyleLambda(KyleLambdaConfig(window=50, min_observations=5))
        rng = np.random.default_rng(42)
        for _ in range(50):
            v = rng.standard_normal()
            dp = 2.0 * v
            est.update(dp, v)
        assert est.lambda_value is not None
        assert abs(est.lambda_value - 2.0) < 1e-6

    def test_linear_with_intercept(self) -> None:
        """Dp = 3.0 + 1.5 * V => lambda ~ 1.5."""
        est = KyleLambda(KyleLambdaConfig(window=60, min_observations=5))
        rng = np.random.default_rng(99)
        for _ in range(60):
            v = rng.standard_normal()
            dp = 3.0 + 1.5 * v
            est.update(dp, v)
        assert est.lambda_value is not None
        assert abs(est.lambda_value - 1.5) < 1e-6

    def test_noisy_linear_relationship(self) -> None:
        """Lambda recovered within tolerance from noisy data."""
        true_lambda = 0.5
        est = KyleLambda(KyleLambdaConfig(window=500, min_observations=20))
        rng = np.random.default_rng(7)
        for _ in range(500):
            v = rng.standard_normal() * 10.0
            noise = rng.standard_normal() * 0.1
            dp = true_lambda * v + noise
            est.update(dp, v)
        assert est.lambda_value is not None
        assert abs(est.lambda_value - true_lambda) < 0.05

    def test_negative_lambda(self) -> None:
        """Negative lambda (contrarian impact) is recoverable."""
        est = KyleLambda(KyleLambdaConfig(window=50, min_observations=5))
        rng = np.random.default_rng(11)
        for _ in range(50):
            v = rng.standard_normal()
            dp = -1.0 * v
            est.update(dp, v)
        assert est.lambda_value is not None
        assert abs(est.lambda_value - (-1.0)) < 1e-6


# ---------------------------------------------------------------------------
# Estimate: zero lambda for noise
# ---------------------------------------------------------------------------


class TestZeroLambda:
    """When there is no relationship, lambda should be near zero."""

    def test_pure_noise(self) -> None:
        """Independent price changes and volumes => lambda ~ 0."""
        est = KyleLambda(KyleLambdaConfig(window=1000, min_observations=20))
        rng = np.random.default_rng(123)
        for _ in range(1000):
            dp = rng.standard_normal()
            v = rng.standard_normal()
            est.update(dp, v)
        assert est.lambda_value is not None
        assert abs(est.lambda_value) < 0.15  # generous tolerance for 1000 obs


# ---------------------------------------------------------------------------
# Estimate: insufficient observations
# ---------------------------------------------------------------------------


class TestInsufficientObservations:
    """Lambda is None until min_observations is reached."""

    def test_returns_none_initially(self, default_estimator: KyleLambda) -> None:
        assert default_estimator.lambda_value is None
        assert default_estimator.r_squared is None
        assert default_estimator.estimate() is None

    def test_returns_none_below_threshold(self) -> None:
        est = KyleLambda(KyleLambdaConfig(min_observations=10))
        for i in range(9):
            est.update(float(i), float(i))
        assert est.lambda_value is None

    def test_returns_value_at_threshold(self) -> None:
        est = KyleLambda(KyleLambdaConfig(min_observations=10))
        for i in range(10):
            est.update(float(i) * 2.0, float(i))
        assert est.lambda_value is not None


# ---------------------------------------------------------------------------
# Estimate: window drops old data
# ---------------------------------------------------------------------------


class TestWindowDropsOldData:
    """Ring buffer enforces the window size."""

    def test_old_data_evicted(self, small_window: KyleLambda) -> None:
        """After filling window=5, oldest observations are dropped."""
        # Feed 5 obs with lambda ~ 1.0
        for i in range(5):
            small_window.update(float(i), float(i))
        lam_before = small_window.lambda_value

        # Feed 5 more obs with lambda ~ -1.0, displacing the old ones
        for i in range(5):
            v = float(i + 1)
            small_window.update(-v, v)
        lam_after = small_window.lambda_value

        assert lam_before is not None
        assert lam_after is not None
        assert lam_after < 0  # should now reflect the negative relationship

    def test_n_observations_capped(self, small_window: KyleLambda) -> None:
        """Buffer never exceeds window size."""
        for i in range(20):
            small_window.update(float(i), float(i))
        assert small_window.n_observations == 5


# ---------------------------------------------------------------------------
# Estimate: R-squared values
# ---------------------------------------------------------------------------


class TestRSquared:
    """R-squared reflects goodness of fit."""

    def test_perfect_fit(self) -> None:
        """Exact linear => R^2 ~ 1.0."""
        est = KyleLambda(KyleLambdaConfig(window=50, min_observations=5))
        rng = np.random.default_rng(0)
        for _ in range(50):
            v = rng.standard_normal()
            dp = 2.0 * v + 1.0
            est.update(dp, v)
        assert est.r_squared is not None
        assert est.r_squared > 0.999

    def test_no_fit(self) -> None:
        """Independent noise => R^2 near 0."""
        est = KyleLambda(KyleLambdaConfig(window=1000, min_observations=20))
        rng = np.random.default_rng(77)
        for _ in range(1000):
            est.update(rng.standard_normal(), rng.standard_normal())
        assert est.r_squared is not None
        assert est.r_squared < 0.05

    def test_r_squared_between_zero_and_one(self) -> None:
        """Noisy linear relationship => 0 < R^2 < 1."""
        est = KyleLambda(KyleLambdaConfig(window=200, min_observations=20))
        rng = np.random.default_rng(55)
        for _ in range(200):
            v = rng.standard_normal()
            dp = 0.5 * v + rng.standard_normal() * 0.5
            est.update(dp, v)
        assert est.r_squared is not None
        assert 0.0 < est.r_squared < 1.0


# ---------------------------------------------------------------------------
# Update: ring buffer behavior, recomputation
# ---------------------------------------------------------------------------


class TestUpdate:
    """Update appends to the buffer and triggers recomputation."""

    def test_increments_n_observations(self, default_estimator: KyleLambda) -> None:
        assert default_estimator.n_observations == 0
        default_estimator.update(1.0, 1.0)
        assert default_estimator.n_observations == 1

    def test_recomputes_on_each_update(self) -> None:
        """Lambda changes as new data arrives."""
        est = KyleLambda(KyleLambdaConfig(window=30, min_observations=5))
        # Feed positive relationship
        for i in range(10):
            est.update(float(i), float(i))
        lam1 = est.lambda_value

        # Feed more with different slope
        for _ in range(20):
            est.update(0.0, 10.0)
        lam2 = est.lambda_value

        assert lam1 is not None
        assert lam2 is not None
        assert lam1 != lam2


# ---------------------------------------------------------------------------
# Persistence: save/load roundtrip
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save and load preserve full estimator state."""

    def test_roundtrip_with_data(self) -> None:
        est = KyleLambda(KyleLambdaConfig(window=30, min_observations=5))
        rng = np.random.default_rng(1)
        for _ in range(30):
            v = rng.standard_normal()
            est.update(2.0 * v, v)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "kyle.json"
            est.save(path)
            loaded = KyleLambda.load(path)

        assert loaded.lambda_value == pytest.approx(est.lambda_value)
        assert loaded.r_squared == pytest.approx(est.r_squared)
        assert loaded.n_observations == est.n_observations

    def test_roundtrip_empty(self) -> None:
        est = KyleLambda(KyleLambdaConfig(window=10, min_observations=5))

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "kyle.json"
            est.save(path)
            loaded = KyleLambda.load(path)

        assert loaded.lambda_value is None
        assert loaded.r_squared is None
        assert loaded.n_observations == 0

    def test_roundtrip_preserves_config(self) -> None:
        cfg = KyleLambdaConfig(window=42, min_observations=7, regularization=1e-4)
        est = KyleLambda(cfg)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "kyle.json"
            est.save(path)
            loaded = KyleLambda.load(path)

        assert loaded._config.window == 42
        assert loaded._config.min_observations == 7
        assert loaded._config.regularization == pytest.approx(1e-4)

    def test_save_creates_parent_dirs(self) -> None:
        est = KyleLambda()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "nested" / "dir" / "kyle.json"
            est.save(path)
            assert path.exists()

    def test_saved_json_is_valid(self) -> None:
        est = KyleLambda(KyleLambdaConfig(window=10, min_observations=3))
        for i in range(5):
            est.update(float(i), float(i))

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "kyle.json"
            est.save(path)
            raw = json.loads(path.read_text())

        assert "config" in raw
        assert "lambda_value" in raw
        assert "r_squared" in raw
        assert "buffer" in raw
        assert len(raw["buffer"]) == 5


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Edge cases: zero volume, constant price, outliers, etc."""

    def test_zero_volume_all(self) -> None:
        """All zero signed-volume => lambda defined but near zero."""
        est = KyleLambda(KyleLambdaConfig(window=30, min_observations=5))
        rng = np.random.default_rng(3)
        for _ in range(30):
            est.update(rng.standard_normal(), 0.0)
        # With zero volume, X'X is near-singular; ridge keeps it stable.
        # Lambda should be near zero (volume has no predictive power).
        assert est.lambda_value is not None
        assert abs(est.lambda_value) < 1e-4

    def test_constant_price(self) -> None:
        """Constant price change => R^2 = 0."""
        est = KyleLambda(KyleLambdaConfig(window=30, min_observations=5))
        rng = np.random.default_rng(4)
        for _ in range(30):
            est.update(0.0, rng.standard_normal())
        assert est.r_squared is not None
        assert est.r_squared == pytest.approx(0.0, abs=1e-10)
        # Lambda should be near zero since price never changes
        assert est.lambda_value is not None
        assert abs(est.lambda_value) < 1e-6

    def test_outlier_resistance_via_window(self) -> None:
        """Outliers from the past are evicted by the rolling window."""
        est = KyleLambda(KyleLambdaConfig(window=20, min_observations=5))
        # Feed a massive outlier
        est.update(1e6, 1e6)
        # Then fill with clean lambda=1.0 data
        rng = np.random.default_rng(5)
        for _ in range(25):
            v = rng.standard_normal()
            est.update(v, v)
        # Outlier should be evicted; lambda should be near 1.0
        assert est.lambda_value is not None
        assert abs(est.lambda_value - 1.0) < 0.05

    def test_single_observation(self) -> None:
        """One observation is not enough."""
        est = KyleLambda(KyleLambdaConfig(min_observations=2))
        est.update(1.0, 1.0)
        assert est.lambda_value is None

    def test_identical_observations(self) -> None:
        """All identical obs => regularization prevents blow-up."""
        est = KyleLambda(KyleLambdaConfig(window=30, min_observations=5))
        for _ in range(30):
            est.update(1.0, 1.0)
        # Should not raise; lambda is defined (degenerate but stable).
        assert est.lambda_value is not None

    def test_estimate_matches_lambda_value(self) -> None:
        """estimate() and lambda_value return the same thing."""
        est = KyleLambda(KyleLambdaConfig(window=20, min_observations=5))
        rng = np.random.default_rng(8)
        for _ in range(20):
            v = rng.standard_normal()
            est.update(2.0 * v, v)
        assert est.estimate() == est.lambda_value
