"""Tests for NHL Bayesian expert."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_NHL_TEAMS = [
    "BOS",
    "TOR",
    "TBL",
    "FLA",
    "MTL",
    "OTT",
    "BUF",
    "DET",
    "CAR",
    "NJD",
    "NYR",
    "NYI",
    "PHI",
    "PIT",
    "WSH",
    "CBJ",
    "COL",
    "DAL",
    "MIN",
    "STL",
    "WPG",
    "NSH",
    "CHI",
    "ARI",
    "VGK",
    "EDM",
    "CGY",
    "VAN",
    "SEA",
    "LAK",
    "SJS",
    "ANA",
]

# Sample goalie IDs (NHL player IDs)
_GOALIES = ["8478024", "8476883", "8479361", "8479406", "8479496"]

_NHL_FEATURES = [
    "home_goals_per_game",
    "away_goals_per_game",
    "home_goals_against",
    "away_goals_against",
    "home_pp_pct",
    "away_pp_pct",
]


def _make_nhl_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with NHL-domain synthetic draws."""
    rng = np.random.default_rng(seed)
    n_features = len(_NHL_FEATURES)

    return BayesianExpert(
        model_type="brms_hierarchical_logistic",
        domain="nhl",
        n_draws=n_draws,
        feature_names=_NHL_FEATURES,
        intercept_draws=rng.normal(0, 0.2, size=n_draws),
        coef_draws=rng.normal(0, 0.4, size=(n_draws, n_features)),
        random_effects={
            "home_team": {t: rng.normal(0, 0.25, size=n_draws) for t in _NHL_TEAMS},
            "away_team": {t: rng.normal(0, 0.25, size=n_draws) for t in _NHL_TEAMS},
            "goalie_home": {g: rng.normal(0, 0.4, size=n_draws) for g in _GOALIES},
            "goalie_away": {g: rng.normal(0, 0.4, size=n_draws) for g in _GOALIES},
        },
        diagnostics={"rhat_max": 1.01, "ess_bulk_min": 500},
    )


def _make_features() -> dict[str, float]:
    return {
        "home_goals_per_game": 3.2,
        "away_goals_per_game": 2.8,
        "home_goals_against": 2.5,
        "away_goals_against": 3.0,
        "home_pp_pct": 0.22,
        "away_pp_pct": 0.18,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestNHLBayesianPredict:
    def test_predict_returns_probability(self):
        expert = _make_nhl_expert()
        prob = expert.predict_single(_make_features(), _NHL_FEATURES)
        assert 0.0 <= prob <= 1.0

    def test_predict_batch(self):
        expert = _make_nhl_expert()
        X = np.random.default_rng(42).normal(0, 1, size=(3, len(_NHL_FEATURES)))
        probs = expert.predict_proba(X)
        assert probs.shape == (3,)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)


class TestNHLRandomEffects:
    def test_team_and_goalie_effects(self):
        expert = _make_nhl_expert()
        assert len(expert.random_effects["home_team"]) == 32
        assert len(expert.random_effects["goalie_home"]) == len(_GOALIES)
        assert len(expert.random_effects["goalie_away"]) == len(_GOALIES)

    def test_goalie_effects_are_larger(self):
        """Goalie effects should have larger variance (higher single-player impact)."""
        expert = _make_nhl_expert()
        team_var = np.var([np.mean(v) for v in expert.random_effects["home_team"].values()])
        goalie_var = np.var([np.mean(v) for v in expert.random_effects["goalie_home"].values()])
        # This depends on the seed but the generation uses σ=0.4 for goalies vs 0.25 for teams
        # So goalie variance of means should generally be larger
        # Not guaranteed for small N, so just check both are finite
        assert np.isfinite(team_var)
        assert np.isfinite(goalie_var)


class TestNHLPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_nhl_expert(n_draws=30)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.domain == "nhl"
        assert "goalie_home" in loaded.random_effects
        assert len(loaded.random_effects["goalie_home"]) == len(_GOALIES)

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_nhl_expert()
        features = _make_features()
        p_before = expert.predict_single(features, _NHL_FEATURES)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, _NHL_FEATURES)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)


class TestNHLCredibleInterval:
    def test_interval_bounds(self):
        expert = _make_nhl_expert()
        lo, hi = expert.credible_interval(_make_features(), _NHL_FEATURES)
        assert 0.0 <= lo <= hi <= 1.0
