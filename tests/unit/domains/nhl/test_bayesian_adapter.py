"""Tests for adapt_extractor_features (NHL Bayesian feature-name adapter)."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from sibyl.domains.nhl.bayesian_expert import adapt_extractor_features


class TestDirectRenames:
    def test_basic_rename(self) -> None:
        """Extractor names map to bayesian-expected names."""
        ext = {
            "home_gf_per_game": 3.2,
            "away_gf_per_game": 2.8,
            "rest_days_home": 2.0,
            "rest_days_away": 1.0,
            "home_back_to_back": 0.0,
            "away_back_to_back": 1.0,
        }
        adapted = adapt_extractor_features(ext)
        assert adapted["home_goals_per_game"] == 3.2
        assert adapted["away_goals_per_game"] == 2.8
        assert adapted["home_rest_days"] == 2.0
        assert adapted["away_rest_days"] == 1.0
        assert adapted["is_home_b2b"] == 0.0
        assert adapted["is_away_b2b"] == 1.0

    def test_save_pct_uses_starter_sv(self) -> None:
        ext = {"home_starter_sv_pct": 0.92, "away_starter_sv_pct": 0.905}
        adapted = adapt_extractor_features(ext)
        assert adapted["home_save_pct"] == 0.92
        assert adapted["away_save_pct"] == 0.905

    def test_recent_form_uses_pythagorean(self) -> None:
        ext = {"home_pythagorean_wpct": 0.58, "away_pythagorean_wpct": 0.49}
        adapted = adapt_extractor_features(ext)
        assert adapted["home_recent_form"] == 0.58
        assert adapted["away_recent_form"] == 0.49

    def test_identity_passthroughs_kept(self) -> None:
        """Names that are identical in both schemas still come through."""
        ext = {
            "home_pp_pct": 0.21,
            "away_pp_pct": 0.18,
            "home_pk_pct": 0.82,
            "away_pk_pct": 0.79,
            "home_shots_per_game": 30.5,
            "away_shots_per_game": 28.4,
        }
        adapted = adapt_extractor_features(ext)
        for k, v in ext.items():
            assert adapted[k] == v


class TestDerivedFeatures:
    def test_goal_diff_per_game_computed(self) -> None:
        ext = {
            "home_gf_per_game": 3.5,
            "home_ga_per_game": 2.5,
            "away_gf_per_game": 2.8,
            "away_ga_per_game": 3.0,
        }
        adapted = adapt_extractor_features(ext)
        assert adapted["home_goal_diff_per_game"] == pytest.approx(1.0)
        assert adapted["away_goal_diff_per_game"] == pytest.approx(-0.2)

    def test_goal_diff_skipped_when_inputs_missing(self) -> None:
        ext = {"home_gf_per_game": 3.0}  # no GA
        adapted = adapt_extractor_features(ext)
        assert "home_goal_diff_per_game" not in adapted


class TestRandomEffectKeys:
    def test_passthrough_random_effects(self) -> None:
        ext = {
            "_home_team": "BOS",
            "_away_team": "TOR",
            "_goalie_home": "8478024",
            "_goalie_away": "8480839",
        }
        adapted = adapt_extractor_features(ext)
        assert adapted["_home_team"] == "BOS"
        assert adapted["_away_team"] == "TOR"
        assert adapted["_goalie_home"] == "8478024"
        assert adapted["_goalie_away"] == "8480839"


class TestDefensive:
    def test_empty_input(self) -> None:
        assert adapt_extractor_features({}) == {}

    def test_none_values_skipped(self) -> None:
        ext = {"home_gf_per_game": None, "away_gf_per_game": 2.5}
        adapted = adapt_extractor_features(ext)
        assert "home_goals_per_game" not in adapted
        assert adapted["away_goals_per_game"] == 2.5

    def test_nan_values_pass_through(self) -> None:
        ext = {"home_gf_per_game": float("nan")}
        adapted = adapt_extractor_features(ext)
        # NaN flows through as a float — bayesian's _build_feature_vector
        # would substitute 0.0 for missing keys, but a NaN value is a
        # different signal (the extractor saw the field but had no data).
        assert math.isnan(adapted["home_goals_per_game"])

    def test_unknown_extractor_keys_ignored(self) -> None:
        """Keys not in the mapping shouldn't pollute the adapted dict."""
        ext = {
            "some_unrelated_feature": 42.0,
            "home_gf_per_game": 3.0,
            "home_ga_per_game": 2.5,
        }
        adapted = adapt_extractor_features(ext)
        assert "some_unrelated_feature" not in adapted
        assert adapted["home_goals_per_game"] == 3.0
        assert adapted["home_goal_diff_per_game"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Integration: real Bayesian artifact + adapted features → finite probability
# ---------------------------------------------------------------------------


_BAYESIAN_ARTIFACT = Path("models/nhl_bayesian_v1/bayesian/posterior.json")


@pytest.mark.skipif(
    not _BAYESIAN_ARTIFACT.exists(),
    reason="Bayesian artifact not present in this checkout",
)
def test_bayesian_predict_with_adapted_features_returns_finite_prob() -> None:
    """End-to-end: load real artifact, feed adapted extractor features, get prob."""
    from sibyl.domains.nhl.bayesian_expert import NHLBayesianExpert

    expert = NHLBayesianExpert.load(_BAYESIAN_ARTIFACT.parent)
    assert expert.is_fitted

    # Plausible mid-season values for two teams.
    extractor_features = {
        "home_gf_per_game": 3.2,
        "away_gf_per_game": 2.9,
        "home_ga_per_game": 2.6,
        "away_ga_per_game": 2.7,
        "home_pp_pct": 0.22,
        "away_pp_pct": 0.20,
        "home_pk_pct": 0.83,
        "away_pk_pct": 0.80,
        "home_shots_per_game": 31.0,
        "away_shots_per_game": 28.5,
        "home_shooting_pct": 0.10,
        "away_shooting_pct": 0.09,
        "home_starter_sv_pct": 0.918,
        "away_starter_sv_pct": 0.905,
        "home_win_pct_season": 0.58,
        "away_win_pct_season": 0.49,
        "home_pythagorean_wpct": 0.59,
        "away_pythagorean_wpct": 0.48,
        "rest_days_home": 2.0,
        "rest_days_away": 1.0,
        "home_back_to_back": 0.0,
        "away_back_to_back": 1.0,
        "_home_team": "BOS",
        "_away_team": "TOR",
        "_goalie_home": "",
        "_goalie_away": "",
    }
    adapted = adapt_extractor_features(extractor_features)

    prob = expert.predict_single(adapted, expert.feature_names)

    # Probability must be finite and in (0, 1) — a fully-zeroed feature
    # vector with this artifact's intercept happens to be ~0.55, so a
    # probability close to 0.5 with non-trivial features is exactly what
    # we expect.
    assert math.isfinite(prob)
    assert 0.0 < prob < 1.0
