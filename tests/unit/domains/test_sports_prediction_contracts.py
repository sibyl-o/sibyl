"""Parser-to-model regressions for the sports pipeline audit.

Only the learned score and feature source are replaced: the production parsers,
probability conversions and fitted calibration objects run normally.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser
from sibyl.learning.beta_calibration import BetaCalibrator
from sibyl.learning.venn_abers import VennAbersCalibrator


class _LearnedHead:
    def predict_proba(self, features):
        return np.array([[0.3, 0.7]])

    def predict(self, features):
        return np.array([3.0])


@pytest.fixture(params=["mlb", "nhl"])
def sports_model(request, monkeypatch):
    model = MLBPredictionModel() if request.param == "mlb" else NHLPredictionModel()
    model._loaded = True
    model._feature_names = ["home_form", "away_form"]
    model._win_prob_model = _LearnedHead()
    model._spread_model = _LearnedHead()
    model._total_model = _LearnedHead()
    monkeypatch.setattr(model, "_extract_features", lambda *args: {"home_form": 1, "away_form": 2})
    return request.param, model


def _predict(domain, model, *, away=False, contract_type="win", games=True):
    if domain == "mlb":
        ticker = f"KXMLBGAME-26SEP151900BOSNYY-{'BOS' if away else 'NYY'}"
        parser = MLBContractParser()
    else:
        ticker = f"KXNHLGAME-26OCT15BOSTOR-{'BOS' if away else 'TOR'}"
        parser = NHLContractParser()
    meta = parser.parse(ticker)
    assert meta is not None
    if contract_type != "win":
        meta.contract_type = contract_type
        meta.extra.update(line=3.5, direction="over")
    context = (
        pd.DataFrame([{"game_date": "2026-01-01", "home_team": "NYY", "away_team": "BOS"}])
        if games
        else pd.DataFrame()
    )
    return model.predict_full(ticker, meta, games_df=context)


def _calibrate(model):
    # A deliberately non-identity beta map exposes feeding calibrated scores
    # into a VA calibrator fitted on the raw home-win score distribution.
    model._beta_cal = BetaCalibrator()
    model._beta_cal.a, model._beta_cal.b, model._beta_cal.c = 1.0, -1.0, -2.0
    va = VennAbersCalibrator()
    va.fit([0.1, 0.2, 0.4, 0.6, 0.8, 0.9], [0, 0, 0, 1, 1, 1])
    model._venn_abers = va
    return va


def test_moneyline_prices_the_named_team(sports_model):
    domain, model = sports_model
    home = _predict(domain, model)
    away = _predict(domain, model, away=True)
    assert home["confidence"] > 0
    assert home["probability"] == pytest.approx(0.7)
    assert away["probability"] == pytest.approx(0.3)
    assert home["probability"] + away["probability"] == pytest.approx(1.0)


@pytest.mark.parametrize("away", [False, True])
def test_win_interval_uses_raw_home_score_and_contract_side(sports_model, away):
    domain, model = sports_model
    va = _calibrate(model)
    lower, upper = va.predict_interval(0.7)
    if away:
        lower, upper = 1.0 - upper, 1.0 - lower
    result = _predict(domain, model, away=away)
    assert (result["prob_lower"], result["prob_upper"]) == pytest.approx((lower, upper))


@pytest.mark.parametrize("contract_type", ["total", "spread", "puck_line"])
def test_non_win_contract_does_not_reuse_win_interval(sports_model, contract_type):
    domain, model = sports_model
    _calibrate(model)
    result = _predict(domain, model, contract_type=contract_type)
    assert result["prob_lower"] is None
    assert result["prob_upper"] is None


def test_unscored_game_does_not_publish_a_calibration_interval(sports_model):
    domain, model = sports_model
    _calibrate(model)
    result = _predict(domain, model, games=False)
    assert result["confidence"] == 0
    assert result["prob_lower"] is None
    assert result["prob_upper"] is None


@pytest.mark.parametrize("sports_model", ["mlb"], indirect=True)
def test_mlb_away_probability_and_settlement_refer_to_same_team(sports_model):
    domain, model = sports_model
    from sibyl.cli.factory import _make_mlb_settler

    class FinalGames:
        def fetch_all(self, query, params):
            # Home NYY won: the away BOS contract must settle NO.
            return [(7, 2, "Final")]

    ticker = "KXMLBGAME-26SEP151900BOSNYY-BOS"
    assert _make_mlb_settler(db=FinalGames())({ticker}) == [(ticker, False)]
    assert _predict(domain, model, away=True)["probability"] == pytest.approx(0.3)
