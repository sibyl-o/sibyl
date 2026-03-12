"""Tests for multi-horizon ensemble."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from sibyl.domains.equities.horizon_ensemble import HorizonEnsemble


@pytest.fixture()
def _mock_model_dirs(tmp_path: Path) -> dict[int, str]:
    """Create mock model artifact directories for 3 horizons."""
    dirs: dict[int, str] = {}
    for horizon, ic, ic_std in [(5, 0.03, 0.15), (21, 0.05, 0.18), (63, 0.02, 0.22)]:
        d = tmp_path / f"model_{horizon}d"
        d.mkdir()

        # Mock XGBoost model file (just needs to exist for loading)
        (d / "model.json").write_text("{}")

        features = ["feat_a", "feat_b", "feat_c"]
        (d / "feature_names.json").write_text(json.dumps(features))
        (d / "metadata.json").write_text(
            json.dumps(
                {
                    "metrics": {
                        "rank_ic": ic,
                        "rank_ic_std": ic_std,
                    },
                    "target_horizon_days": horizon,
                }
            )
        )
        dirs[horizon] = str(d)
    return dirs


class TestHorizonEnsemble:
    def test_empty_ensemble(self) -> None:
        ens = HorizonEnsemble()
        assert not ens.is_loaded
        assert ens.predict({}) == 0.5
        assert ens.horizons == []

    def test_from_dirs_missing_dir(self, tmp_path: Path) -> None:
        ens = HorizonEnsemble.from_dirs({5: str(tmp_path / "nonexistent")})
        assert not ens.is_loaded

    @patch("xgboost.XGBRegressor")
    def test_from_dirs_loads_models(
        self, mock_xgb_cls: MagicMock, _mock_model_dirs: dict[int, str]
    ) -> None:
        # Mock the regressor instance
        mock_model = MagicMock()
        mock_xgb_cls.return_value = mock_model

        ens = HorizonEnsemble.from_dirs(_mock_model_dirs)
        assert ens.is_loaded
        assert sorted(ens.horizons) == [5, 21, 63]
        assert len(ens.weights) == 3
        # All weights sum to 1
        assert abs(sum(ens.weights.values()) - 1.0) < 1e-6

    @patch("xgboost.XGBRegressor")
    def test_inverse_variance_weighting(
        self, mock_xgb_cls: MagicMock, _mock_model_dirs: dict[int, str]
    ) -> None:
        mock_xgb_cls.return_value = MagicMock()
        ens = HorizonEnsemble.from_dirs(_mock_model_dirs)

        # Lower IC std → higher weight
        # 5d: std=0.15 → var=0.0225 → inv=44.4
        # 21d: std=0.18 → var=0.0324 → inv=30.9
        # 63d: std=0.22 → var=0.0484 → inv=20.7
        assert ens.weights[5] > ens.weights[21] > ens.weights[63]

    def test_predict_blends(self) -> None:
        ens = HorizonEnsemble()
        m5, m21, m63 = MagicMock(), MagicMock(), MagicMock()
        m5.predict.return_value = np.array([0.7])
        m21.predict.return_value = np.array([0.5])
        m63.predict.return_value = np.array([0.3])
        ens._models = {5: m5, 21: m21, 63: m63}
        ens._feature_names = {5: ["a"], 21: ["a"], 63: ["a"]}
        ens._weights = {5: 0.5, 21: 0.3, 63: 0.2}
        ens._loaded = True

        result = ens.predict({"a": 1.0})
        expected = 0.7 * 0.5 + 0.5 * 0.3 + 0.3 * 0.2
        assert abs(result - expected) < 1e-6

    def test_predict_clamps_output(self) -> None:
        ens = HorizonEnsemble()
        m = MagicMock()
        m.predict.return_value = np.array([1.5])  # out of bounds
        ens._models = {21: m}
        ens._feature_names = {21: ["a"]}
        ens._weights = {21: 1.0}
        ens._loaded = True

        result = ens.predict({"a": 1.0})
        assert result == 1.0

    def test_predict_all_diagnostics(self) -> None:
        ens = HorizonEnsemble()
        m5, m21 = MagicMock(), MagicMock()
        m5.predict.return_value = np.array([0.6])
        m21.predict.return_value = np.array([0.4])
        ens._models = {5: m5, 21: m21}
        ens._feature_names = {5: ["a"], 21: ["a"]}
        ens._weights = {5: 0.5, 21: 0.5}
        ens._loaded = True

        result = ens.predict_all({"a": 1.0})
        assert "blended_rank" in result
        assert result["per_horizon"] == {5: 0.6, 21: 0.4}
        assert result["n_models"] == 2
        assert abs(result["blended_rank"] - 0.5) < 1e-6

    def test_predict_partial_failure(self) -> None:
        """If one model fails, ensemble uses remaining models."""
        ens = HorizonEnsemble()
        m_good = MagicMock()
        m_good.predict.return_value = np.array([0.6])
        m_bad = MagicMock()
        m_bad.predict.side_effect = RuntimeError("boom")

        ens._models = {5: m_bad, 21: m_good}
        ens._feature_names = {5: ["a"], 21: ["a"]}
        ens._weights = {5: 0.5, 21: 0.5}
        ens._loaded = True

        result = ens.predict({"a": 1.0})
        assert abs(result - 0.6) < 1e-6

    def test_to_dict(self) -> None:
        ens = HorizonEnsemble()
        ens._models = {5: MagicMock(), 21: MagicMock()}
        ens._feature_names = {5: ["a", "b"], 21: ["a", "b", "c"]}
        ens._weights = {5: 0.6, 21: 0.4}
        ens._metadata = {
            5: {"metrics": {"rank_ic": 0.03}},
            21: {"metrics": {"rank_ic": 0.05}},
        }
        ens._loaded = True

        d = ens.to_dict()
        assert 5 in d["horizons"]
        assert 21 in d["horizons"]
        assert d["horizons"][5]["n_features"] == 2
        assert d["horizons"][21]["weight"] == 0.4

    @patch("xgboost.XGBRegressor")
    def test_equal_weights_fallback(self, mock_xgb_cls: MagicMock, tmp_path: Path) -> None:
        """When IC std is zero or missing, use equal weights."""
        d = tmp_path / "model_21d"
        d.mkdir()
        (d / "model.json").write_text("{}")
        (d / "feature_names.json").write_text(json.dumps(["a"]))
        (d / "metadata.json").write_text(
            json.dumps({"metrics": {"rank_ic": 0.05, "rank_ic_std": 0.0}})
        )

        d2 = tmp_path / "model_5d"
        d2.mkdir()
        (d2 / "model.json").write_text("{}")
        (d2 / "feature_names.json").write_text(json.dumps(["a"]))
        (d2 / "metadata.json").write_text(json.dumps({"metrics": {"rank_ic": 0.03}}))

        mock_xgb_cls.return_value = MagicMock()
        ens = HorizonEnsemble.from_dirs({5: str(d2), 21: str(d)})
        # Both should have equal weight since std=0 → fallback var=1.0
        assert abs(ens.weights[5] - ens.weights[21]) < 1e-6
