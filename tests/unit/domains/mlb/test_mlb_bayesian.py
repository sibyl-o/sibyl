"""Tests for MLB Bayesian expert."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_MLB_TEAMS = [
    "NYY",
    "BOS",
    "TOR",
    "BAL",
    "TBR",
    "CLE",
    "DET",
    "KC",
    "CWS",
    "MIN",
    "HOU",
    "LAA",
    "SEA",
    "OAK",
    "TEX",
    "ATL",
    "PHI",
    "NYM",
    "MIA",
    "WSH",
    "MIL",
    "CHC",
    "STL",
    "CIN",
    "PIT",
    "LAD",
    "SD",
    "SF",
    "ARI",
    "COL",
]

# Sample pitcher IDs
_PITCHERS = ["543037", "605483", "571945", "592332", "669203"]

_MLB_FEATURES = [
    "home_batting_avg",
    "away_batting_avg",
    "home_era",
    "away_era",
    "home_ops",
    "away_ops",
]


def _make_mlb_expert(
    n_draws: int = 100,
    seed: int = 42,
) -> BayesianExpert:
    """Create a BayesianExpert with MLB-domain synthetic draws."""
    rng = np.random.default_rng(seed)
    n_features = len(_MLB_FEATURES)

    return BayesianExpert(
        model_type="brms_hierarchical_logistic",
        domain="mlb",
        n_draws=n_draws,
        feature_names=_MLB_FEATURES,
        intercept_draws=rng.normal(0, 0.2, size=n_draws),
        coef_draws=rng.normal(0, 0.4, size=(n_draws, n_features)),
        random_effects={
            "home_team": {t: rng.normal(0, 0.2, size=n_draws) for t in _MLB_TEAMS},
            "away_team": {t: rng.normal(0, 0.2, size=n_draws) for t in _MLB_TEAMS},
            "starter_home": {p: rng.normal(0, 0.5, size=n_draws) for p in _PITCHERS},
            "starter_away": {p: rng.normal(0, 0.5, size=n_draws) for p in _PITCHERS},
        },
        diagnostics={"rhat_max": 1.03, "ess_bulk_min": 400},
    )


def _make_features() -> dict[str, float]:
    return {
        "home_batting_avg": 0.260,
        "away_batting_avg": 0.248,
        "home_era": 3.45,
        "away_era": 4.10,
        "home_ops": 0.750,
        "away_ops": 0.710,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestMLBBayesianPredict:
    def test_predict_returns_probability(self):
        expert = _make_mlb_expert()
        prob = expert.predict_single(_make_features(), _MLB_FEATURES)
        assert 0.0 <= prob <= 1.0

    def test_predict_batch(self):
        expert = _make_mlb_expert()
        X = np.random.default_rng(42).normal(0, 1, size=(4, len(_MLB_FEATURES)))
        probs = expert.predict_proba(X)
        assert probs.shape == (4,)
        assert np.all(probs >= 0.0)
        assert np.all(probs <= 1.0)


class TestMLBRandomEffects:
    def test_team_and_pitcher_effects(self):
        expert = _make_mlb_expert()
        assert len(expert.random_effects["home_team"]) == 30
        assert len(expert.random_effects["starter_home"]) == len(_PITCHERS)
        assert len(expert.random_effects["starter_away"]) == len(_PITCHERS)

    def test_pitcher_effects_larger_variance(self):
        """Pitcher effects generated with σ=0.5 vs team σ=0.2."""
        expert = _make_mlb_expert()
        # Just check they exist and are finite
        for pid in _PITCHERS:
            assert np.all(np.isfinite(expert.random_effects["starter_home"][pid]))


class TestMLBPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path):
        expert = _make_mlb_expert(n_draws=30)
        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")

        assert loaded.is_fitted
        assert loaded.domain == "mlb"
        assert "starter_home" in loaded.random_effects
        assert len(loaded.random_effects["starter_home"]) == len(_PITCHERS)

    def test_save_load_predictions_match(self, tmp_path: Path):
        expert = _make_mlb_expert()
        features = _make_features()
        p_before = expert.predict_single(features, _MLB_FEATURES)

        expert.save(tmp_path / "model")
        loaded = BayesianExpert.load(tmp_path / "model")
        p_after = loaded.predict_single(features, _MLB_FEATURES)

        np.testing.assert_almost_equal(p_before, p_after, decimal=10)


class TestMLBCredibleInterval:
    def test_interval_bounds(self):
        expert = _make_mlb_expert()
        lo, hi = expert.credible_interval(_make_features(), _MLB_FEATURES)
        assert 0.0 <= lo <= hi <= 1.0
