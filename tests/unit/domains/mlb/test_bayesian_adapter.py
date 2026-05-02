"""Tests for adapt_extractor_features (MLB Bayesian feature-name adapter)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from sibyl.domains.mlb.bayesian_expert import adapt_extractor_features


class TestDirectRenames:
    def test_starter_era_diff_passthrough(self) -> None:
        """Direct match: extractor already emits starter_era_diff."""
        ext = {"starter_era_diff": -0.4}
        assert adapt_extractor_features(ext)["starter_era_diff"] == -0.4

    def test_bullpen_era_diff_passthrough(self) -> None:
        ext = {"bullpen_era_diff": 0.7}
        assert adapt_extractor_features(ext)["bullpen_era_diff"] == 0.7

    def test_team_ops_diff_renames_from_ops_diff(self) -> None:
        ext = {"ops_diff": 0.05}
        assert adapt_extractor_features(ext)["team_ops_diff"] == 0.05


class TestDiffDerivations:
    def test_starter_whip_diff_computed(self) -> None:
        ext = {"home_starter_whip": 1.10, "away_starter_whip": 1.30}
        adapted = adapt_extractor_features(ext)
        assert adapted["starter_whip_diff"] == pytest.approx(-0.20)

    def test_win_pct_diff_computed(self) -> None:
        ext = {"home_win_pct_season": 0.62, "away_win_pct_season": 0.45}
        adapted = adapt_extractor_features(ext)
        assert adapted["win_pct_diff"] == pytest.approx(0.17)

    def test_rest_days_diff_computed(self) -> None:
        ext = {"home_days_rest": 2.0, "away_days_rest": 0.0}
        adapted = adapt_extractor_features(ext)
        assert adapted["rest_days_diff"] == pytest.approx(2.0)

    def test_scoring_trend_diff_computed(self) -> None:
        ext = {"home_scoring_trend_7g": 0.6, "away_scoring_trend_7g": -0.2}
        adapted = adapt_extractor_features(ext)
        assert adapted["scoring_trend_diff"] == pytest.approx(0.8)

    def test_starter_kbb_diff_uses_30g_window(self) -> None:
        ext = {"home_starter_kbb_30g": 4.5, "away_starter_kbb_30g": 3.0}
        adapted = adapt_extractor_features(ext)
        assert adapted["starter_kbb_diff"] == pytest.approx(1.5)

    def test_diff_skipped_when_inputs_missing(self) -> None:
        ext = {"home_starter_whip": 1.20}  # no away_starter_whip
        adapted = adapt_extractor_features(ext)
        assert "starter_whip_diff" not in adapted


class TestRandomEffectKeys:
    def test_passthrough_random_effects(self) -> None:
        ext = {
            "_home_team": "NYY",
            "_away_team": "BOS",
            "_starter_home": "543037",
            "_starter_away": "605483",
        }
        adapted = adapt_extractor_features(ext)
        assert adapted["_home_team"] == "NYY"
        assert adapted["_starter_home"] == "543037"


class TestDefensive:
    def test_empty_input(self) -> None:
        assert adapt_extractor_features({}) == {}

    def test_unknown_keys_dropped(self) -> None:
        ext = {"random_garbage_field": 42, "starter_era_diff": -0.3}
        adapted = adapt_extractor_features(ext)
        assert "random_garbage_field" not in adapted
        assert adapted["starter_era_diff"] == -0.3

    def test_none_values_skipped(self) -> None:
        ext = {"home_starter_whip": None, "away_starter_whip": 1.30}
        adapted = adapt_extractor_features(ext)
        assert "starter_whip_diff" not in adapted

    def test_string_values_skipped_in_diff(self) -> None:
        ext = {"home_days_rest": "not a number", "away_days_rest": 1.0}
        adapted = adapt_extractor_features(ext)
        assert "rest_days_diff" not in adapted


# ---------------------------------------------------------------------------
# Integration: real artifact + adapted features → finite probability
# ---------------------------------------------------------------------------


_BAYESIAN_ARTIFACT = Path("models/mlb_bayesian_v1/bayesian/posterior.json")


@pytest.mark.skipif(
    not _BAYESIAN_ARTIFACT.exists(),
    reason="MLB Bayesian artifact not present in this checkout",
)
def test_bayesian_predict_with_adapted_features_returns_finite_prob() -> None:
    """End-to-end: load real artifact, feed adapted extractor features."""
    from sibyl.domains.mlb.bayesian_expert import MLBBayesianExpert

    expert = MLBBayesianExpert.load(_BAYESIAN_ARTIFACT.parent)
    assert expert.is_fitted

    extractor_features = {
        "starter_era_diff": -0.5,
        "bullpen_era_diff": 0.3,
        "ops_diff": 0.04,
        "home_starter_whip": 1.15,
        "away_starter_whip": 1.30,
        "home_starter_kbb_30g": 4.2,
        "away_starter_kbb_30g": 3.1,
        "home_win_pct_season": 0.58,
        "away_win_pct_season": 0.49,
        "home_days_rest": 1.0,
        "away_days_rest": 0.0,
        "home_scoring_trend_7g": 0.4,
        "away_scoring_trend_7g": -0.1,
        "_home_team": "NYY",
        "_away_team": "BOS",
        "_starter_home": "",
        "_starter_away": "",
    }
    adapted = adapt_extractor_features(extractor_features)
    prob = expert.predict_single(adapted, expert.feature_names)

    assert math.isfinite(prob)
    assert 0.0 < prob < 1.0
