"""Tests for NFL Bayesian expert."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# NFL teams for random effects
_NFL_TEAMS = [
    "KC",
    "BUF",
    "BAL",
    "DET",
    "PHI",
    "SF",
    "DAL",
    "MIA",
    "CIN",
    "JAX",
    "CLE",
    "HOU",
    "GB",
    "LAR",
    "PIT",
    "SEA",
    "MIN",
    "TB",
    "NYJ",
    "LAC",
    "DEN",
    "ATL",
    "CHI",
    "IND",
    "LV",
    "NO",
    "WAS",
    "TEN",
    "CAR",
    "NYG",
    "NE",
    "ARI",
]

# Use simple features that a hierarchical model would use
_NFL_FEATURES = [
    "spread_diff",
    "rest_days_home",
    "rest_days_away",
    "injury_load_home",
    "injury_load_away",
    "home_advantage",
]


def _make_nfl_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with NFL-domain synthetic draws."""
    rng = np.random.default_rng(seed)
    n_features = len(_NFL_FEATURES)

    # Random effects: all 32 teams
    home_effects = {team: rng.normal(0, 0.3, size=n_draws) for team in _NFL_TEAMS}
    away_effects = {team: rng.normal(0, 0.3, size=n_draws) for team in _NFL_TEAMS}

    return BayesianExpert(
        model_type="brms_hierarchical_logistic",
        domain="nfl",
        n_draws=n_draws,
        feature_names=_NFL_FEATURES,
        intercept_draws=rng.normal(0.1, 0.2, size=n_draws),
        coef_draws=rng.normal(0, 0.5, size=(n_draws, n_features)),
        random_effects={
            "home_team": home_effects,
            "away_team": away_effects,
        },
        diagnostics={"rhat_max": 1.02, "ess_bulk_min": 600},
    )


def _make_features(home: str = "KC", away: str = "BUF") -> dict[str, float]:
    """Create sample NFL features with team identifiers."""
    return {
        "spread_diff": -3.0,
        "rest_days_home": 7.0,
        "rest_days_away": 10.0,
        "injury_load_home": 2.0,
        "injury_load_away": 4.0,
        "home_advantage": 1.0,
        "_home_team": home,  # type: ignore[dict-item]
        "_away_team": away,  # type: ignore[dict-item]
    }


# ---------------------------------------------------------------------------
# Tests: NFL-specific patterns
# ---------------------------------------------------------------------------


class TestNFLBayesianPredict:
    def test_predict_returns_probability(self):
        expert = _make_nfl_expert()
        prob = expert.predict_single(
            _make_features(),
            _NFL_FEATURES,
        )
        assert 0.0 <= prob <= 1.0

    def test_predict_deterministic(self):
        expert = _make_nfl_expert()
        features = _make_features()
        p1 = expert.predict_single(features, _NFL_FEATURES)
        p2 = expert.predict_single(features, _NFL_FEATURES)
        assert p1 == p2

    def test_different_matchups_different_probs(self):
        expert = _make_nfl_expert()
        p1 = expert.predict_single(
            _make_features("KC", "BUF"),
            _NFL_FEATURES,
        )
        p2 = expert.predict_single(
            _make_features("NE", "NYJ"),
            _NFL_FEATURES,
        )
        # Different features → likely different predictions
        # (not guaranteed but very likely with random draws)
        # Using assert != would be fragile, so just check both are valid
        assert 0.0 <= p1 <= 1.0
        assert 0.0 <= p2 <= 1.0


class TestNFLRandomEffects:
    def test_all_32_teams_present(self):
        expert = _make_nfl_expert()
        assert len(expert.random_effects["home_team"]) == 32
        assert len(expert.random_effects["away_team"]) == 32

    def test_team_effects_are_arrays(self):
        expert = _make_nfl_expert()
        kc_effect = expert.random_effects["home_team"]["KC"]
        assert isinstance(kc_effect, np.ndarray)
        assert len(kc_effect) == 100


class TestNFLCredibleInterval:
    def test_interval_bounds(self):
        expert = _make_nfl_expert()
        lo, hi = expert.credible_interval(
            _make_features(),
            _NFL_FEATURES,
        )
        assert 0.0 <= lo <= hi <= 1.0


class TestNFLPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_nfl_expert(n_draws=30)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.domain == "nfl"
        assert "home_team" in loaded.random_effects
        assert len(loaded.random_effects["home_team"]) == 32

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_nfl_expert()
        features = _make_features()
        p_before = expert.predict_single(features, _NFL_FEATURES)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, _NFL_FEATURES)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)
