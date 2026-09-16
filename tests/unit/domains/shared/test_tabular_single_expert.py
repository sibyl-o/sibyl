"""Tests for TabularSingleExpertPredictor (W5.1 sports cohort)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.shared.tabular_single_expert import (
    TabularModelNotLoadedError,
    TabularSingleExpertPredictor,
)

# ─────────────────────────────────────────────────────────────────────
# Helpers — set up fake model directories for both kinds
# ─────────────────────────────────────────────────────────────────────


def _write_xgboost_artifacts(model_dir: Path, feature_names: list[str]) -> None:
    """Train a tiny XGBoost binary classifier and save to model_dir.

    Uses real XGBoost so we exercise the actual load path. The fit is
    deterministic + tiny so the test is fast (< 100ms).
    """
    pytest.importorskip("xgboost")
    import numpy as np
    import xgboost as xgb

    model_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.RandomState(0)
    X = rng.normal(size=(30, len(feature_names))).astype("float32")
    y = (X.sum(axis=1) > 0).astype(int)
    clf = xgb.XGBClassifier(
        n_estimators=4,
        max_depth=2,
        eval_metric="logloss",
    )
    clf.fit(X, y)
    clf.save_model(str(model_dir / "win_prob_model.json"))
    (model_dir / "feature_names.json").write_text(json.dumps(feature_names))
    (model_dir / "train_meta.json").write_text(
        json.dumps(
            {
                "model_kind": "xgboost_binary",
                "model_id": model_dir.name,
                "cohort_version": "v1",
                "feature_cols": feature_names,
            }
        )
    )


def _make_bayesian_loader_cls(*, probability: float, is_fitted: bool = True) -> type:
    """Build a fake BayesianExpert subclass with a deterministic predict.

    Avoids the full R + Stan posterior infrastructure for unit tests.
    """

    class _FakeBayesianExpert:
        def __init__(self, prob: float, fitted: bool) -> None:
            self._prob = prob
            self.is_fitted = fitted

        @classmethod
        def load(cls, path: Path) -> _FakeBayesianExpert:
            (path / "posterior.json").read_text()  # assert file readable
            return cls(probability, is_fitted)

        def predict_single(self, features: dict[str, float], feature_names: list[str]) -> float:
            return self._prob

    return _FakeBayesianExpert


# ─────────────────────────────────────────────────────────────────────
# XGBoost path
# ─────────────────────────────────────────────────────────────────────


class TestXGBoostPath:
    def test_load_and_predict_xgboost_artifact(self, tmp_path: Path) -> None:
        pytest.importorskip("xgboost")
        feature_names = ["home_elo", "away_elo", "spread", "rest_diff"]
        _write_xgboost_artifacts(tmp_path / "nfl_v3_test", feature_names)

        pred = TabularSingleExpertPredictor(
            model_id="nfl_v3_test",
            domain="nfl",
            models_root=tmp_path,
        )
        assert pred.architecture == "xgboost_binary"

        result = pred.predict({"home_elo": 1.5, "away_elo": -0.5, "spread": 0.3, "rest_diff": 0.1})
        assert 0.0 <= result.probability <= 1.0
        assert result.model_id == "nfl_v3_test"
        assert result.architecture == "xgboost_binary"
        assert result.metadata["domain"] == "nfl"
        assert result.metadata["cohort_version"] == "v1"

    def test_xgboost_starved_features_refused(self, tmp_path: Path) -> None:
        pytest.importorskip("xgboost")
        _write_xgboost_artifacts(tmp_path / "nfl_v3_test", ["a", "b", "c"])
        pred = TabularSingleExpertPredictor(
            model_id="nfl_v3_test", domain="nfl", models_root=tmp_path
        )
        # The production sports guard refuses >30% absent trained inputs.
        with pytest.raises(ValueError, match="starved"):
            pred.predict({"a": 0.5})

    def test_xgboost_missing_column_is_nan_but_real_zero_is_preserved(self, tmp_path: Path):
        from unittest.mock import Mock

        import numpy as np

        _write_xgboost_artifacts(tmp_path / "nfl_fixture", ["a", "b", "c", "d"])
        pred = TabularSingleExpertPredictor(
            model_id="nfl_fixture", domain="nfl", models_root=tmp_path
        )
        pred._model = Mock()
        pred._model.predict_proba.return_value = np.array([[0.3, 0.7]])
        assert pred.predict({"a": 0.0, "c": 2.0, "d": 3.0}).probability == 0.7
        vector = pred._model.predict_proba.call_args.args[0]
        assert vector[0, 0] == 0.0
        assert np.isnan(vector[0, 1])

    @pytest.mark.parametrize("value", [None, float("nan"), float("inf")])
    def test_xgboost_unusable_values_refused(self, tmp_path: Path, value):
        from unittest.mock import Mock

        _write_xgboost_artifacts(tmp_path / "nfl_fixture", ["a", "b"])
        pred = TabularSingleExpertPredictor(
            model_id="nfl_fixture", domain="nfl", models_root=tmp_path
        )
        pred._model = Mock()
        with pytest.raises(ValueError, match="starved"):
            pred.predict({"a": 1.0, "b": value})
        pred._model.predict_proba.assert_not_called()

    def test_xgboost_missing_artifact_raises(self, tmp_path: Path) -> None:
        (tmp_path / "nfl_v3_empty").mkdir()
        with pytest.raises(FileNotFoundError, match="XGBoost artifact not found"):
            TabularSingleExpertPredictor(
                model_id="nfl_v3_empty", domain="nfl", models_root=tmp_path
            )

    def test_missing_model_dir_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError, match="model dir not found"):
            TabularSingleExpertPredictor(
                model_id="never_trained", domain="nfl", models_root=tmp_path
            )


# ─────────────────────────────────────────────────────────────────────
# Bayesian path
# ─────────────────────────────────────────────────────────────────────


class TestBayesianPath:
    def _setup_bayesian_dir(self, model_dir: Path) -> None:
        bay = model_dir / "bayesian"
        bay.mkdir(parents=True, exist_ok=True)
        (bay / "posterior.json").write_text("{}")
        (model_dir / "feature_names.json").write_text(json.dumps(["home_elo", "spread"]))
        (model_dir / "train_meta.json").write_text(
            json.dumps(
                {
                    "model_kind": "bayesian",
                    "model_id": model_dir.name,
                    "cohort_version": "v1",
                }
            )
        )

    def test_loads_bayesian_via_subclass(self, tmp_path: Path) -> None:
        self._setup_bayesian_dir(tmp_path / "nfl_bayesian_test")
        loader = _make_bayesian_loader_cls(probability=0.72)
        pred = TabularSingleExpertPredictor(
            model_id="nfl_bayesian_test",
            domain="nfl",
            models_root=tmp_path,
            bayesian_loader_cls=loader,
        )
        assert pred.architecture == "bayesian"
        result = pred.predict({"home_elo": 1500.0, "spread": -3.0})
        assert result.probability == pytest.approx(0.72)
        assert result.metadata["model_id"] == "nfl_bayesian_test"

    def test_bayesian_requires_loader_cls(self, tmp_path: Path) -> None:
        self._setup_bayesian_dir(tmp_path / "nfl_bayesian_test")
        with pytest.raises(RuntimeError, match="bayesian_loader_cls is required"):
            TabularSingleExpertPredictor(
                model_id="nfl_bayesian_test",
                domain="nfl",
                models_root=tmp_path,
            )

    def test_unfitted_bayesian_raises(self, tmp_path: Path) -> None:
        self._setup_bayesian_dir(tmp_path / "nfl_bayesian_unfit")
        loader = _make_bayesian_loader_cls(probability=0.5, is_fitted=False)
        with pytest.raises(TabularModelNotLoadedError, match="is_fitted=False"):
            TabularSingleExpertPredictor(
                model_id="nfl_bayesian_unfit",
                domain="nfl",
                models_root=tmp_path,
                bayesian_loader_cls=loader,
            )

    def test_bayesian_missing_posterior_raises(self, tmp_path: Path) -> None:
        # Sidecar declares bayesian but posterior.json doesn't exist
        d = tmp_path / "nfl_bayesian_test"
        d.mkdir()
        (d / "train_meta.json").write_text(json.dumps({"model_kind": "bayesian"}))
        loader = _make_bayesian_loader_cls(probability=0.5)
        with pytest.raises(FileNotFoundError, match="posterior not found"):
            TabularSingleExpertPredictor(
                model_id="nfl_bayesian_test",
                domain="nfl",
                models_root=tmp_path,
                bayesian_loader_cls=loader,
            )


# ─────────────────────────────────────────────────────────────────────
# Kind detection fallback
# ─────────────────────────────────────────────────────────────────────


class TestKindDetectionFallback:
    def test_detects_bayesian_when_sidecar_missing(self, tmp_path: Path) -> None:
        """Without train_meta.json, presence of bayesian/posterior.json
        signals Bayesian kind."""
        d = tmp_path / "nfl_no_sidecar"
        (d / "bayesian").mkdir(parents=True)
        (d / "bayesian" / "posterior.json").write_text("{}")
        loader = _make_bayesian_loader_cls(probability=0.55)
        pred = TabularSingleExpertPredictor(
            model_id="nfl_no_sidecar",
            domain="nfl",
            models_root=tmp_path,
            bayesian_loader_cls=loader,
        )
        assert pred.architecture == "bayesian"

    def test_defaults_to_xgboost_when_no_marker(self, tmp_path: Path) -> None:
        """Without sidecar AND without bayesian/posterior.json, default
        to xgboost_binary (then fail on missing artifact)."""
        d = tmp_path / "nfl_bare"
        d.mkdir()
        with pytest.raises(FileNotFoundError, match="XGBoost artifact not found"):
            TabularSingleExpertPredictor(
                model_id="nfl_bare",
                domain="nfl",
                models_root=tmp_path,
            )


# ─────────────────────────────────────────────────────────────────────
# Metadata round-trip
# ─────────────────────────────────────────────────────────────────────


class TestMetadataStitching:
    def test_metadata_carries_cohort_version_from_sidecar(self, tmp_path: Path) -> None:
        pytest.importorskip("xgboost")
        _write_xgboost_artifacts(tmp_path / "nfl_v17_xgb", ["a", "b"])
        pred = TabularSingleExpertPredictor(
            model_id="nfl_v17_xgb",
            domain="nfl",
            models_root=tmp_path,
        )
        result = pred.predict({"a": 0.5, "b": -0.5})
        # Sidecar says cohort_version=v1; metadata should reflect that.
        assert result.metadata["cohort_version"] == "v1"
        assert result.metadata["model_id"] == "nfl_v17_xgb"
        assert result.metadata["architecture"] == "xgboost_binary"

    def test_metadata_falls_back_to_model_id_suffix(self, tmp_path: Path) -> None:
        """Without sidecar cohort_version, parse from model_id suffix."""
        pytest.importorskip("xgboost")
        # Build an XGBoost dir but omit cohort_version from sidecar.
        d = tmp_path / "nfl_v3"
        d.mkdir()
        import numpy as np
        import xgboost as xgb

        rng = np.random.RandomState(0)
        X = rng.normal(size=(30, 2)).astype("float32")
        y = (X.sum(axis=1) > 0).astype(int)
        clf = xgb.XGBClassifier(n_estimators=4, max_depth=2, eval_metric="logloss")
        clf.fit(X, y)
        clf.save_model(str(d / "win_prob_model.json"))
        (d / "feature_names.json").write_text(json.dumps(["a", "b"]))
        # Sidecar without cohort_version
        (d / "train_meta.json").write_text(json.dumps({"model_kind": "xgboost_binary"}))
        pred = TabularSingleExpertPredictor(model_id="nfl_v3", domain="nfl", models_root=tmp_path)
        result = pred.predict({"a": 0.5, "b": -0.5})
        assert result.metadata["cohort_version"] == "v3"
