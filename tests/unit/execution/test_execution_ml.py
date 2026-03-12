"""Tests for XGBoost execution ML selector."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.execution.execution_ml import ExecutionMLSelector, ExecutionMLTrainer

FEATURE_NAMES = [
    "spread_bps",
    "depth_ratio",
    "mid_volatility",
    "hawkes_intensity",
    "fill_probability",
    "vpin",
    "edge_cents",
    "kelly_fraction",
    "hour_of_day",
    "regime_state",
]


def _full_features(**overrides: float) -> dict[str, float]:
    """Return a complete feature dict with defaults."""
    base = {
        "spread_bps": 10.0,
        "depth_ratio": 1.5,
        "mid_volatility": 0.02,
        "hawkes_intensity": 1.0,
        "fill_probability": 0.7,
        "vpin": 0.3,
        "edge_cents": 5.0,
        "kelly_fraction": 0.1,
        "hour_of_day": 14.0,
        "regime_state": 1.0,
    }
    base.update(overrides)
    return base


class TestExecutionMLSelector:
    def test_predict_returns_valid_style(self):
        sel = ExecutionMLSelector()
        style = sel.predict(_full_features())
        assert style in ("ioc", "limit_best", "passive")

    def test_predict_unfitted_returns_default(self):
        sel = ExecutionMLSelector()
        style = sel.predict({"spread_bps": 10.0})
        assert style == "ioc"

    def test_save_load_roundtrip(self, tmp_path):
        sel = ExecutionMLSelector()
        path = tmp_path / "exec_ml.json"
        sel.save(str(path))
        loaded = ExecutionMLSelector.load(str(path))
        assert loaded is not None

    def test_is_fitted_property(self):
        sel = ExecutionMLSelector()
        assert not sel.is_fitted


class TestExecutionMLTrainer:
    def test_fit_from_records(self):
        rng = np.random.RandomState(42)
        records = []
        for _ in range(200):
            features = {
                "spread_bps": rng.uniform(1, 50),
                "depth_ratio": rng.uniform(0.5, 3.0),
                "mid_volatility": rng.uniform(0.001, 0.05),
                "hawkes_intensity": rng.uniform(0.5, 5.0),
                "fill_probability": rng.uniform(0.1, 1.0),
                "vpin": rng.uniform(0.0, 1.0),
                "edge_cents": rng.randint(1, 20),
                "kelly_fraction": rng.uniform(0.01, 0.3),
                "hour_of_day": rng.randint(0, 24),
                "regime_state": rng.randint(0, 3),
            }
            if features["spread_bps"] > 20:
                best_style = "passive"
            elif features["spread_bps"] < 5:
                best_style = "ioc"
            else:
                best_style = "limit_best"
            records.append({"features": features, "best_style": best_style})

        trainer = ExecutionMLTrainer(n_estimators=10, max_depth=3)
        selector = trainer.fit(records)
        assert selector.is_fitted

        # Verify it learned the spread->style pattern
        tight = selector.predict(_full_features(spread_bps=2.0))
        assert tight == "ioc"

    def test_fit_insufficient_data(self):
        trainer = ExecutionMLTrainer()
        with pytest.raises(ValueError, match="records"):
            trainer.fit([])

    def test_save_load_fitted_model(self, tmp_path):
        rng = np.random.RandomState(42)
        records = []
        for _ in range(50):
            features = {k: rng.uniform(0, 10) for k in FEATURE_NAMES}
            records.append({"features": features, "best_style": "ioc"})
        trainer = ExecutionMLTrainer(n_estimators=10, max_depth=3)
        selector = trainer.fit(records)
        path = tmp_path / "exec_ml.json"
        selector.save(str(path))
        loaded = ExecutionMLSelector.load(str(path))
        assert loaded.is_fitted
        # Predictions should match
        feats = _full_features()
        assert selector.predict(feats) == loaded.predict(feats)
