"""Tests for Venn-ABERS prediction intervals in NFLPredictionModel."""

from __future__ import annotations

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.learning.venn_abers import VennAbersCalibrator


def _make_calibrator() -> VennAbersCalibrator:
    cal = VennAbersCalibrator()
    scores = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9]
    labels = [0, 0, 0, 0, 1, 1, 1, 1, 1]
    cal.fit(scores, labels)
    return cal


def _nfl_metadata(**extra) -> ContractMetadata:
    defaults = {
        "home_team": "KC",
        "away_team": "BUF",
        "season": 2026,
    }
    defaults.update(extra)
    return ContractMetadata(
        domain="nfl",
        contract_type="win",
        raw_id="KXNFL-26-WIN-KC",
        extra=defaults,
    )


class TestNFLModelWithCalibrator:
    def test_predict_full_includes_intervals_when_loaded(self):
        """When model is loaded with venn_abers, intervals should be in output."""
        import numpy as np

        model = NFLPredictionModel()
        # Mock a loaded model
        mock_xgb = type(
            "MockXGB",
            (),
            {
                "predict": lambda self, X: np.array([3.5]),
                "predict_proba": lambda self, X: np.array([[0.35, 0.65]]),
            },
        )()
        model._spread_model = mock_xgb
        model._total_model = mock_xgb
        model._win_prob_model = mock_xgb
        # A real (non-starved) feature vector so the starvation guard does not
        # short-circuit to the conf=0 stub — this test exercises the venn-abers
        # interval path, which is only reached on a genuine prediction.
        model._feature_names = ["f0", "f1", "f2"]
        model._get_features = lambda *a, **k: {"f0": 1.0, "f1": 2.0, "f2": 3.0}
        model._loaded = True
        model._venn_abers = _make_calibrator()

        result = model.predict_full("KXNFL-26-WIN-KC", _nfl_metadata(), week=5)
        assert "prob_lower" in result
        assert "prob_upper" in result
        if result["prob_lower"] is not None:
            assert result["prob_lower"] <= result["prob_upper"]

    def test_predict_full_no_intervals_without_calibrator(self):
        """Without calibrator, no interval keys or None values."""
        import numpy as np

        model = NFLPredictionModel()
        mock_xgb = type(
            "MockXGB",
            (),
            {
                "predict": lambda self, X: np.array([3.5]),
                "predict_proba": lambda self, X: np.array([[0.35, 0.65]]),
            },
        )()
        model._spread_model = mock_xgb
        model._total_model = mock_xgb
        model._win_prob_model = mock_xgb
        model._feature_names = []
        model._loaded = True

        result = model.predict_full("KXNFL-26-WIN-KC", _nfl_metadata(), week=5)
        # prob_lower/prob_upper should be None when no calibrator
        assert result.get("prob_lower") is None
        assert result.get("prob_upper") is None

    def test_venn_abers_load_from_model_dir(self, tmp_path):
        cal = _make_calibrator()
        cal.save(tmp_path / "venn_abers.json")

        loaded = VennAbersCalibrator.load(tmp_path / "venn_abers.json")
        lo, hi = loaded.predict_interval(0.6)
        assert lo <= hi

    def test_unload_clears_venn_abers(self):
        model = NFLPredictionModel()
        model._venn_abers = _make_calibrator()
        model.unload()
        assert model._venn_abers is None


class TestNFLModelVennAbersDefault:
    def test_venn_abers_none_by_default(self):
        model = NFLPredictionModel()
        assert model._venn_abers is None

    def test_interval_ordering(self):
        """prob_lower <= prob_upper for various scores."""
        cal = _make_calibrator()
        for score in [0.1, 0.3, 0.5, 0.7, 0.9]:
            lo, hi = cal.predict_interval(score)
            assert lo <= hi
