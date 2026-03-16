"""Tests for HorizonOptimizer."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.learning.horizon_optimizer import (
    HorizonOptimizationResult,
    HorizonOptimizer,
    HorizonResult,
)


class TestHorizonResult:
    def test_basic_creation(self):
        hr = HorizonResult(horizon=7, metrics={"brier": 0.15})
        assert hr.horizon == 7
        assert hr.metrics["brier"] == 0.15
        assert hr.model is None

    def test_with_model(self):
        model = MagicMock()
        hr = HorizonResult(horizon=14, metrics={}, model=model)
        assert hr.model is model


class TestHorizonOptimizationResult:
    def test_horizon_ranking_minimize(self):
        results = [
            HorizonResult(horizon=7, metrics={"brier": 0.20}),
            HorizonResult(horizon=1, metrics={"brier": 0.10}),
            HorizonResult(horizon=14, metrics={"brier": 0.30}),
        ]
        r = HorizonOptimizationResult(
            best_horizon=1,
            best_metric_name="brier",
            best_metric_value=0.10,
            all_results=results,
            comparison_table={},
        )
        assert r.horizon_ranking == [1, 7, 14]


class TestHorizonOptimizer:
    """Core optimizer tests."""

    def test_empty_horizons_raises(self):
        with pytest.raises(ValueError, match="non-empty"):
            HorizonOptimizer(horizons=[])

    def test_invalid_direction_raises(self):
        with pytest.raises(ValueError, match="metric_direction"):
            HorizonOptimizer(horizons=[1], metric_direction="up")

    def test_minimize_picks_lowest(self):
        def train_fn(horizon: int):
            model = f"model_{horizon}"
            metrics = {"brier": 0.05 * horizon}
            return model, metrics

        opt = HorizonOptimizer(horizons=[1, 3, 7, 14], metric_name="brier")
        result = opt.optimize(train_fn)
        assert result.best_horizon == 1
        assert result.best_metric_value == pytest.approx(0.05)
        assert result.best_metric_name == "brier"

    def test_maximize_picks_highest(self):
        def train_fn(horizon: int):
            return f"model_{horizon}", {"accuracy": 0.1 * horizon}

        opt = HorizonOptimizer(
            horizons=[1, 3, 7],
            metric_name="accuracy",
            metric_direction="maximize",
        )
        result = opt.optimize(train_fn)
        assert result.best_horizon == 7
        assert result.best_metric_value == pytest.approx(0.7)

    def test_single_horizon(self):
        """Degenerate case: single horizon still works."""

        def train_fn(horizon: int):
            return "model", {"brier": 0.20}

        opt = HorizonOptimizer(horizons=[21], metric_name="brier")
        result = opt.optimize(train_fn)
        assert result.best_horizon == 21
        assert len(result.all_results) == 1

    def test_comparison_table_populated(self):
        def train_fn(horizon: int):
            return None, {"brier": 0.1 * horizon, "accuracy": 0.8}

        opt = HorizonOptimizer(horizons=[1, 3, 7])
        result = opt.optimize(train_fn)
        assert set(result.comparison_table.keys()) == {1, 3, 7}
        assert "brier" in result.comparison_table[1]
        assert "accuracy" in result.comparison_table[1]

    def test_keep_all_models(self):
        call_count = 0

        def train_fn(horizon: int):
            nonlocal call_count
            call_count += 1
            return MagicMock(name=f"model_{horizon}"), {"brier": 0.1}

        opt = HorizonOptimizer(horizons=[1, 7])
        result = opt.optimize(train_fn, keep_all_models=True)
        # All models stored
        for r in result.all_results:
            assert r.model is not None

    def test_no_keep_models_retrains_best(self):
        calls: list[int] = []

        def train_fn(horizon: int):
            calls.append(horizon)
            return MagicMock(), {"brier": 0.05 * horizon}

        opt = HorizonOptimizer(horizons=[1, 3, 7])
        result = opt.optimize(train_fn, keep_all_models=False)
        # Should retrain best (horizon=1) as the last call
        assert calls[-1] == 1
        # Best result gets the retrained model
        best_result = [r for r in result.all_results if r.horizon == result.best_horizon][0]
        assert best_result.model is not None
        # Non-best results have no model stored
        non_best = [r for r in result.all_results if r.horizon != result.best_horizon]
        for r in non_best:
            assert r.model is None

    def test_failed_horizon_skipped(self):
        """Horizons that raise exceptions are skipped."""

        def train_fn(horizon: int):
            if horizon == 3:
                raise RuntimeError("boom")
            return None, {"brier": 0.1 * horizon}

        opt = HorizonOptimizer(horizons=[1, 3, 7])
        result = opt.optimize(train_fn)
        assert len(result.all_results) == 2
        assert all(r.horizon != 3 for r in result.all_results)

    def test_all_horizons_fail_raises(self):
        def train_fn(horizon: int):
            raise RuntimeError("all fail")

        opt = HorizonOptimizer(horizons=[1, 3])
        with pytest.raises(RuntimeError, match="All horizons failed"):
            opt.optimize(train_fn)

    def test_missing_metric_handled(self):
        """If metric is missing from some horizons, treated as inf/nan."""

        def train_fn(horizon: int):
            if horizon == 1:
                return None, {"other": 1.0}  # missing "brier"
            return None, {"brier": 0.2}

        opt = HorizonOptimizer(horizons=[1, 7], metric_name="brier")
        result = opt.optimize(train_fn)
        assert result.best_horizon == 7

    def test_horizon_ranking_property(self):
        def train_fn(horizon: int):
            brier = {1: 0.25, 3: 0.15, 7: 0.20, 14: 0.10}
            return None, {"brier": brier[horizon]}

        opt = HorizonOptimizer(horizons=[1, 3, 7, 14])
        result = opt.optimize(train_fn)
        assert result.horizon_ranking == [14, 3, 7, 1]
