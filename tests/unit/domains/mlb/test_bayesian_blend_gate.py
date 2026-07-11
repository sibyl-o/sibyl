"""Tripwire tests for the MLB/NHL Bayesian blend defensive gate (Item 5).

MLB defaults to ``bayesian_blend=0.0`` because the shipped posterior was trained
on synthetic pitcher ids — the starter random effect (the largest variance
component) is dead at inference, so blending it in could only hurt. These tests
lock that default and prove the blend is genuinely CONSULTED when enabled, so it
can never silently no-op (the gap the investigator flagged: no test asserted the
blend actually moved the prediction).
"""

from __future__ import annotations

import numpy as np

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.bayesian_expert import MLBBayesianExpert
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.nhl.model import NHLPredictionModel

_FEATS = [
    "starter_era_diff",
    "starter_whip_diff",
    "starter_kbb_diff",
    "team_ops_diff",
    "bullpen_era_diff",
    "win_pct_diff",
    "rest_days_diff",
    "scoring_trend_diff",
]


def _high_prob_expert() -> MLBBayesianExpert:
    # intercept = +3 (sigmoid ≈ 0.95), coef = 0, so the prediction is
    # intercept-only and clearly != 0.5 regardless of feature values.
    n = 20
    return MLBBayesianExpert(
        model_type="brms_hierarchical_logistic",
        domain="mlb",
        n_draws=n,
        feature_names=_FEATS,
        intercept_draws=np.full(n, 3.0),
        coef_draws=np.zeros((n, len(_FEATS))),
        random_effects={
            "home_team": {},
            "away_team": {},
            "starter_home": {},
            "starter_away": {},
        },
    )


def _meta() -> ContractMetadata:
    return ContractMetadata(
        domain="mlb",
        contract_type="win",
        raw_id="KXMLB-26-WIN-NYY",
        extra={"team": "NYY", "season": 2026},
    )


def _predict(model: MLBPredictionModel):
    return model.predict_full("KXMLB-26-WIN-NYY", _meta(), home_team="NYY", away_team="BOS")


def test_mlb_default_blend_is_zero():
    # The defensive gate: MLB ships with the Bayesian blend OFF.
    assert MLBPredictionModel()._bayesian_blend == 0.0


def test_nhl_default_blend_is_zero_and_configurable():
    # ADR-025: default 0.4 → 0.0 — the NHL posterior was trained in the
    # leaky-feature era; re-enable only via an honest re-fit candidate.
    assert NHLPredictionModel()._bayesian_blend == 0.0
    assert NHLPredictionModel(bayesian_blend=0.4)._bayesian_blend == 0.4


def test_blend_zero_with_expert_equals_no_expert():
    expert = _high_prob_expert()
    with_expert = MLBPredictionModel(bayesian_blend=0.0)
    with_expert._loaded = True
    with_expert._bayesian_expert = expert

    no_expert = MLBPredictionModel(bayesian_blend=0.5)
    no_expert._loaded = True  # no expert injected -> blend can't fire

    assert _predict(with_expert)["probability"] == _predict(no_expert)["probability"]


def test_blend_consulted_when_enabled():
    expert = _high_prob_expert()
    off = MLBPredictionModel(bayesian_blend=0.0)
    off._loaded = True
    off._bayesian_expert = expert

    on = MLBPredictionModel(bayesian_blend=0.5)
    on._loaded = True
    on._bayesian_expert = expert

    # The fitted high-probability expert moves the prediction ONLY when the
    # blend weight is positive — proving the blend is actually consulted.
    assert _predict(off)["probability"] != _predict(on)["probability"]
