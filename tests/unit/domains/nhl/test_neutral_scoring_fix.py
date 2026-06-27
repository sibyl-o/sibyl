"""Regression: an EMPTY games_df must fall through to the honest no-edge stub.

Mirror of the MLB fix (#1095). Before the fix, ``extracted`` gated on
``games_df is not None``, which accepts an *empty* DataFrame — so on an
un-ingested season NHL ran its models on an all-NaN feature row and returned a
**fake-confident neutral** (probability ~0.5 but ``confidence`` > 0) instead of
the honest ``probability=0.5 / confidence=0.0`` stub. Confidence is the
definitive tell: 0.0 (stub) vs 0.75 (model ran).

These tests drive the REAL ``predict_full`` extraction gate with a loaded model
whose XGBoost sub-models + ``_extract_features`` are stubbed (no live DB).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.model import NHLPredictionModel


class _StubProba:
    def predict_proba(self, X):  # noqa: N803 (sklearn convention)
        return np.array([[0.3, 0.7]])  # -> home_win_prob = 0.7


class _StubReg:
    def __init__(self, value: float) -> None:
        self._v = value

    def predict(self, X):  # noqa: N803
        return np.array([self._v])


def _loaded_model(monkeypatch) -> NHLPredictionModel:
    """A model that is past the unloaded/futures early-returns and reaches the
    games_df extraction gate — with extraction + sub-models stubbed."""
    m = NHLPredictionModel()
    m._loaded = True
    m._win_prob_model = _StubProba()
    m._spread_model = _StubReg(1.0)
    m._total_model = _StubReg(6.0)
    m._feature_names = ["f0"]
    m._feature_schema = None
    m._beta_cal = None
    m._bayesian_expert = None
    m.calibration_tracker = None
    m._venn_abers = None
    m._psi_monitor = None
    m._puck_std = 2.0  # -> confidence 0.75 when extraction runs
    # Real gate, stubbed extraction so we don't need live game data.
    monkeypatch.setattr(m, "_extract_features", lambda game, ctx: {"f0": 1.0})
    return m


def _meta() -> ContractMetadata:
    return ContractMetadata(
        domain="nhl",
        contract_type="moneyline",
        raw_id="KXNHL-26-BOS",
        extra={"home_team": "BOS", "away_team": "NYR", "season": 2026},
    )


def test_empty_games_df_returns_honest_stub(monkeypatch):
    m = _loaded_model(monkeypatch)
    result = m.predict_full(
        "test",
        _meta(),
        home_team="BOS",
        away_team="NYR",
        games_df=pd.DataFrame(),  # empty — must NOT be treated as data-present
    )
    # The fix: empty frame -> extracted=False -> honest stub.
    assert result["confidence"] == pytest.approx(0.0)
    assert result["probability"] == pytest.approx(0.5)


def test_nonempty_games_df_runs_models(monkeypatch):
    m = _loaded_model(monkeypatch)
    result = m.predict_full(
        "test",
        _meta(),
        home_team="BOS",
        away_team="NYR",
        games_df=pd.DataFrame({"x": [1]}),  # one row — data present
    )
    # Extraction ran: confidence reflects _puck_std, not the 0.0 stub.
    assert result["confidence"] > 0.0


def test_none_games_df_still_stubs(monkeypatch):
    m = _loaded_model(monkeypatch)
    result = m.predict_full("test", _meta(), home_team="BOS", away_team="NYR")
    assert result["confidence"] == pytest.approx(0.0)
    assert result["probability"] == pytest.approx(0.5)
