"""Tests for the MLB synthetic-pitcher-id guard.

The shipped mlb_bayesian_v1 posterior was trained in train_mlb.R --test (smoke)
mode, so its starter random effects are keyed on synthetic ids 500001..500060
that never match real MLBAM ids at inference — a dead pitcher RE. The guard
detects this and the model force-disables the blend until a real-data retrain.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.mlb.bayesian_expert import (
    MLBBayesianExpert,
    has_synthetic_pitcher_re,
)

_FEATS = ["starter_era_diff", "team_ops_diff", "win_pct_diff"]


def _expert(starter_ids: list[str]) -> MLBBayesianExpert:
    rng = np.random.default_rng(0)
    n = 10
    re = {
        "home_team": {"NYY": rng.normal(0, 0.2, n)},
        "away_team": {"BOS": rng.normal(0, 0.2, n)},
        "starter_home": {pid: rng.normal(0, 0.5, n) for pid in starter_ids},
        "starter_away": {pid: rng.normal(0, 0.5, n) for pid in starter_ids},
    }
    return MLBBayesianExpert(
        model_type="brms_hierarchical_logistic",
        domain="mlb",
        n_draws=n,
        feature_names=_FEATS,
        intercept_draws=rng.normal(0, 0.2, n),
        coef_draws=rng.normal(0, 0.4, (n, len(_FEATS))),
        random_effects=re,
    )


class TestDetection:
    def test_synthetic_band_detected(self):
        assert has_synthetic_pitcher_re(_expert(["500001", "500002", "500060"]))

    def test_real_mlbam_ids_not_flagged(self):
        assert not has_synthetic_pitcher_re(_expert(["543037", "605483", "656605"]))

    def test_empty_starter_re_not_flagged(self):
        # No pitcher RE at all is not the synthetic failure mode.
        rng = np.random.default_rng(0)
        e = MLBBayesianExpert(
            model_type="brms_hierarchical_logistic",
            domain="mlb",
            n_draws=5,
            feature_names=_FEATS,
            intercept_draws=rng.normal(0, 0.2, 5),
            coef_draws=rng.normal(0, 0.4, (5, len(_FEATS))),
            random_effects={"home_team": {"NYY": rng.normal(0, 0.2, 5)}},
        )
        assert not has_synthetic_pitcher_re(e)

    def test_mixed_real_and_synthetic_not_flagged(self):
        # Any real id outside the band means it's not the pure test-mode artifact.
        assert not has_synthetic_pitcher_re(_expert(["500001", "543037"]))

    def test_out_of_band_integer_not_flagged(self):
        assert not has_synthetic_pitcher_re(_expert(["499999", "500061"]))


class TestRealShippedArtifact:
    def test_shipped_mlb_v1_is_real_data_not_synthetic(self):
        # Regression guard: the shipped artifact must be the REAL-data retrain,
        # never the test-mode synthetic one again. (It originally WAS synthetic;
        # the 2026-06 retrain on prod boxscores replaced it.) If a future
        # --test-mode artifact is ever committed, this trips.
        art = Path("models/mlb_bayesian_v1/bayesian")
        if not (art / "posterior.json").exists():
            pytest.skip("mlb_bayesian_v1 artifact not present")
        expert = MLBBayesianExpert.load(art)
        assert not has_synthetic_pitcher_re(expert), (
            "shipped mlb_bayesian_v1 must be the real-data posterior, not the "
            "synthetic test-mode one"
        )
        # And it should carry a real, sizeable pitcher population.
        assert len(expert._random_effects.get("starter_home", {})) >= 100
