"""Tests for the fill probability model."""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path

import numpy as np
import pytest

from sibyl.execution.fill_probability import (
    N_FEATURES,
    FillProbabilityModel,
    FillRecord,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_records(n: int = 200, seed: int = 42) -> list[FillRecord]:
    """Generate synthetic fill records with a known relationship.

    P(fill) increases with depth/horizon, decreases with spread/size.
    """
    rng = np.random.default_rng(seed)
    records: list[FillRecord] = []

    for _ in range(n):
        spread = rng.uniform(1.0, 50.0)
        depth = rng.uniform(0.1, 5.0)
        vol = rng.uniform(0.001, 0.05)
        size = rng.uniform(0.01, 0.5)
        horizon = rng.uniform(1.0, 600.0)

        logit = -0.05 * spread + 0.8 * depth - 2.0 * size + 0.005 * horizon
        p = 1.0 / (1.0 + math.exp(-logit))
        filled = rng.random() < p

        records.append(
            FillRecord(
                spread_bps=spread,
                depth_ratio=depth,
                mid_volatility=vol,
                order_size_pct=size,
                time_horizon_s=horizon,
                filled=filled,
            )
        )
    return records


def _fitted_model(
    n: int = 200,
    seed: int = 42,
    max_iter: int = 2000,
) -> FillProbabilityModel:
    """Return a model fitted on synthetic data."""
    model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
    model.fit(_make_records(n, seed), max_iter=max_iter)
    return model


# ---------------------------------------------------------------------------
# FillRecord basics
# ---------------------------------------------------------------------------


class TestFillRecord:
    """FillRecord is a frozen dataclass with accessible fields."""

    def test_frozen(self) -> None:
        r = FillRecord(
            spread_bps=5.0,
            depth_ratio=1.0,
            mid_volatility=0.01,
            order_size_pct=0.05,
            time_horizon_s=60.0,
            filled=True,
        )
        with pytest.raises(AttributeError):
            r.spread_bps = 10.0  # type: ignore[misc]

    def test_fields_accessible(self) -> None:
        r = FillRecord(
            spread_bps=3.0,
            depth_ratio=2.0,
            mid_volatility=0.02,
            order_size_pct=0.1,
            time_horizon_s=120.0,
            filled=False,
        )
        assert r.spread_bps == 3.0
        assert r.depth_ratio == 2.0
        assert r.mid_volatility == 0.02
        assert r.order_size_pct == 0.1
        assert r.time_horizon_s == 120.0
        assert r.filled is False


# ---------------------------------------------------------------------------
# Fit / predict basics
# ---------------------------------------------------------------------------


class TestFitPredict:
    """Core fit/predict behaviour."""

    def test_fit_sets_is_fitted(self) -> None:
        model = FillProbabilityModel()
        assert not model.is_fitted
        model.fit(_make_records(10), max_iter=10)
        assert model.is_fitted

    def test_predict_before_fit_raises(self) -> None:
        model = FillProbabilityModel()
        with pytest.raises(RuntimeError, match="not fitted"):
            model.predict(5.0, 1.0, 0.01, 0.05, 60.0)

    def test_predict_returns_probability(self) -> None:
        model = _fitted_model()
        p = model.predict(5.0, 2.0, 0.01, 0.05, 120.0)
        assert 0.0 <= p <= 1.0

    def test_fit_requires_min_2_records(self) -> None:
        model = FillProbabilityModel()
        with pytest.raises(ValueError, match=">=? 2"):
            model.fit([_make_records(1)[0]])

    def test_fit_with_exactly_2_records(self) -> None:
        model = FillProbabilityModel()
        records = _make_records(2, seed=99)
        model.fit(records, max_iter=10)
        assert model.is_fitted


# ---------------------------------------------------------------------------
# Directional tests
# ---------------------------------------------------------------------------


class TestDirectional:
    """Model learns correct directional relationships."""

    def test_tight_spread_higher_fill(self) -> None:
        model = _fitted_model(n=500, max_iter=3000)
        base = dict(depth_ratio=2.0, mid_vol=0.01, size_pct=0.05, horizon_s=120.0)
        p_tight = model.predict(spread_bps=2.0, **base)
        p_wide = model.predict(spread_bps=40.0, **base)
        assert p_tight > p_wide

    def test_deep_book_higher_fill(self) -> None:
        model = _fitted_model(n=500, max_iter=3000)
        base = dict(spread_bps=10.0, mid_vol=0.01, size_pct=0.05, horizon_s=120.0)
        p_deep = model.predict(depth_ratio=4.0, **base)
        p_shallow = model.predict(depth_ratio=0.2, **base)
        assert p_deep > p_shallow

    def test_small_size_higher_fill(self) -> None:
        model = _fitted_model(n=500, max_iter=3000)
        base = dict(spread_bps=10.0, depth_ratio=2.0, mid_vol=0.01, horizon_s=120.0)
        p_small = model.predict(size_pct=0.02, **base)
        p_large = model.predict(size_pct=0.45, **base)
        assert p_small > p_large

    def test_long_horizon_higher_fill(self) -> None:
        model = _fitted_model(n=500, max_iter=3000)
        base = dict(spread_bps=10.0, depth_ratio=2.0, mid_vol=0.01, size_pct=0.05)
        p_long = model.predict(horizon_s=500.0, **base)
        p_short = model.predict(horizon_s=5.0, **base)
        assert p_long > p_short


# ---------------------------------------------------------------------------
# Sigmoid
# ---------------------------------------------------------------------------


class TestSigmoid:
    """Numerically stable sigmoid."""

    def test_sigmoid_at_zero(self) -> None:
        result = FillProbabilityModel._sigmoid(np.array([0.0]))
        assert result[0] == pytest.approx(0.5)

    def test_sigmoid_large_positive(self) -> None:
        result = FillProbabilityModel._sigmoid(np.array([500.0]))
        assert result[0] == pytest.approx(1.0, abs=1e-10)

    def test_sigmoid_large_negative(self) -> None:
        result = FillProbabilityModel._sigmoid(np.array([-500.0]))
        assert result[0] == pytest.approx(0.0, abs=1e-10)

    def test_sigmoid_no_nan_or_inf(self) -> None:
        z = np.array([-1000.0, -500.0, -1.0, 0.0, 1.0, 500.0, 1000.0])
        result = FillProbabilityModel._sigmoid(z)
        assert not np.any(np.isnan(result))
        assert not np.any(np.isinf(result))

    def test_sigmoid_monotonic(self) -> None:
        z = np.linspace(-10.0, 10.0, 100)
        result = FillProbabilityModel._sigmoid(z)
        assert np.all(np.diff(result) >= 0)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save/load roundtrip and error handling."""

    def test_save_load_roundtrip(self) -> None:
        model = _fitted_model()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "model.json"
            model.save(path)
            loaded = FillProbabilityModel.load(path)

        assert loaded.is_fitted
        p1 = model.predict(10.0, 2.0, 0.01, 0.05, 60.0)
        p2 = loaded.predict(10.0, 2.0, 0.01, 0.05, 60.0)
        assert p1 == pytest.approx(p2)

    def test_save_unfitted_raises(self) -> None:
        model = FillProbabilityModel()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "model.json"
            with pytest.raises(RuntimeError, match="unfitted"):
                model.save(path)

    def test_save_creates_parent_dirs(self) -> None:
        model = _fitted_model(n=10, max_iter=10)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "nested" / "deep" / "model.json"
            model.save(path)
            assert path.exists()

    def test_json_structure(self) -> None:
        model = _fitted_model(n=10, max_iter=10)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "model.json"
            model.save(path)
            raw = json.loads(path.read_text())

        assert "weights" in raw
        assert "bias" in raw
        assert "mean" in raw
        assert "std" in raw
        assert len(raw["weights"]) == N_FEATURES
        assert len(raw["mean"]) == N_FEATURES
        assert len(raw["std"]) == N_FEATURES
        assert isinstance(raw["bias"], float)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Degenerate inputs and boundary conditions."""

    def test_all_same_label_true(self) -> None:
        """All-filled records still fit without error."""
        records = [
            FillRecord(
                spread_bps=float(i),
                depth_ratio=1.0,
                mid_volatility=0.01,
                order_size_pct=0.05,
                time_horizon_s=60.0,
                filled=True,
            )
            for i in range(10)
        ]
        model = FillProbabilityModel()
        model.fit(records, max_iter=100)
        assert model.is_fitted
        p = model.predict(5.0, 1.0, 0.01, 0.05, 60.0)
        assert 0.0 <= p <= 1.0

    def test_all_same_label_false(self) -> None:
        """All-unfilled records still fit without error."""
        records = [
            FillRecord(
                spread_bps=float(i),
                depth_ratio=1.0,
                mid_volatility=0.01,
                order_size_pct=0.05,
                time_horizon_s=60.0,
                filled=False,
            )
            for i in range(10)
        ]
        model = FillProbabilityModel()
        model.fit(records, max_iter=100)
        assert model.is_fitted

    def test_constant_features_handled(self) -> None:
        """All identical features => std clamped to 1, no division by zero."""
        records = [
            FillRecord(
                spread_bps=5.0,
                depth_ratio=1.0,
                mid_volatility=0.01,
                order_size_pct=0.05,
                time_horizon_s=60.0,
                filled=i % 2 == 0,
            )
            for i in range(20)
        ]
        model = FillProbabilityModel()
        model.fit(records, max_iter=100)
        p = model.predict(5.0, 1.0, 0.01, 0.05, 60.0)
        assert not math.isnan(p)
        assert not math.isinf(p)

    def test_negative_spread_no_crash(self) -> None:
        """Negative spread_bps (unusual but shouldn't crash)."""
        model = _fitted_model(n=10, max_iter=10)
        p = model.predict(-5.0, 1.0, 0.01, 0.05, 60.0)
        assert 0.0 <= p <= 1.0

    def test_zero_horizon_no_crash(self) -> None:
        """Zero time horizon shouldn't crash."""
        model = _fitted_model(n=10, max_iter=10)
        p = model.predict(5.0, 1.0, 0.01, 0.05, 0.0)
        assert 0.0 <= p <= 1.0

    def test_deterministic_predictions(self) -> None:
        """Same input produces same output."""
        model = _fitted_model()
        args = (10.0, 2.0, 0.01, 0.05, 120.0)
        p1 = model.predict(*args)
        p2 = model.predict(*args)
        assert p1 == p2

    def test_n_features_constant(self) -> None:
        """N_FEATURES is 7 (5 original + queue_depth_ratio + hawkes_intensity)."""
        assert N_FEATURES == 7
