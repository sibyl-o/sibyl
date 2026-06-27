"""Regression tests for the MLB empty-context neutral-scoring fix.

Background
----------
PR #1055 fixed the *dropped-season-key* root cause: ``get_prediction_context``
now always carries ``season`` (defaults to the current MLB season), so the
plugin queries the supporting DataFrames instead of returning an empty context.
That fix is already guarded by ``test_plugin.py::
test_context_defaults_to_current_season_without_config``.

This file guards the *second* half of the same starvation class, in the model:
when the queried ``games_df`` comes back EMPTY (current season not yet ingested,
or off-season), ``predict_full`` must fall through to the honest no-edge stub
(``probability == 0.5`` for a bare model, ``confidence == 0.0``) rather than run
XGBoost on an all-NaN feature vector — which previously produced a
fake-confident neutral (``prob ~0.51`` / ``conf ~0.55``) that masqueraded as a
real ~50/50 call. The bug was that ``games_df is not None`` accepts an empty
``pd.DataFrame()`` (an empty frame is not ``None``).

These tests stub the loaded XGBoost models so no real artifact / DB is needed,
but they drive the REAL ``MLBPredictionModel.predict_full`` extraction-gate
logic and the REAL ``MLBDomainPlugin.get_prediction_context`` builder.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser
from sibyl.domains.mlb.plugin import MLBDomainPlugin, _current_mlb_season

# A real game-moneyline contract: away=STL, home=CHC. The real parser populates
# home_team/away_team/season in metadata.extra, so the model's team check passes
# and the games_df emptiness is the only gate under test.
_GAME_CONTRACT = "KXMLBGAME-25SEP281820STLCHC-CHC"

# Stub win-probability output P(home win) = 0.72 — distinguishable from 0.5 so a
# leaked extraction-path call is obvious.
_STUB_HOME_WIN_PROB = 0.72


class _RecordingClassifier:
    """Stub XGBClassifier that records whether it was consulted."""

    def __init__(self) -> None:
        self.called = False

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        self.called = True
        return np.array([[1.0 - _STUB_HOME_WIN_PROB, _STUB_HOME_WIN_PROB]])


class _StubRegressor:
    def __init__(self, value: float) -> None:
        self._value = value

    def predict(self, X: np.ndarray) -> np.ndarray:
        return np.array([self._value], dtype=np.float32)


class _StubExtractor:
    """Stand-in feature extractor — returns a fixed feature dict so the test
    never depends on real DataFrame content."""

    def extract(self, game: dict, **_kwargs) -> dict[str, float]:
        return {"f1": 1.0, "f2": 2.0}


def _loaded_stub_model() -> tuple[MLBPredictionModel, _RecordingClassifier]:
    """A bare ``MLBPredictionModel`` flagged loaded with stub artifacts.

    No beta_cal / venn_abers / bayesian / conformal / psi, so the no-edge stub
    probability is exactly 0.5 (uncalibrated).
    """
    model = MLBPredictionModel()
    clf = _RecordingClassifier()
    model._win_prob_model = clf
    model._spread_model = _StubRegressor(1.5)
    model._total_model = _StubRegressor(8.0)
    model._feature_names = ["f1", "f2"]
    model._feature_extractor = _StubExtractor()
    model._loaded = True
    return model, clf


def _meta():
    meta = MLBContractParser().parse(_GAME_CONTRACT)
    assert meta is not None
    # Sanity: the parser populates the team identifiers the model needs.
    assert meta.extra["home_team"] == "CHC"
    assert meta.extra["away_team"] == "STL"
    return meta


class TestEmptyGamesDfHonestStub:
    """An empty games_df must yield the honest no-edge stub, not a fake-confident
    neutral from XGBoost-on-NaN."""

    def test_empty_dataframe_returns_half_and_zero_confidence(self) -> None:
        model, clf = _loaded_stub_model()
        result = model.predict_full(_GAME_CONTRACT, _meta(), season=2026, games_df=pd.DataFrame())
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == 0.0
        # The extraction path (and thus XGBoost) must NOT run on empty data.
        assert clf.called is False

    def test_none_dataframe_returns_half_and_zero_confidence(self) -> None:
        # Pre-existing behaviour (no DB / no games_df) — locked in alongside the fix.
        model, clf = _loaded_stub_model()
        result = model.predict_full(_GAME_CONTRACT, _meta(), season=2026)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == 0.0
        assert clf.called is False


class TestNonEmptyGamesDfExtractionPath:
    """A non-empty games_df must flip extraction on — proving the gate keys on
    emptiness, not merely on the fix darkening everything."""

    def test_nonempty_dataframe_runs_extraction(self) -> None:
        model, clf = _loaded_stub_model()
        games_df = pd.DataFrame({"home_team": ["CHC"], "away_team": ["STL"]})
        result = model.predict_full(_GAME_CONTRACT, _meta(), season=2026, games_df=games_df)
        # Win contract → probability is the model's P(home win), and confidence
        # is positive (the extraction path was taken).
        assert clf.called is True
        assert result["probability"] == pytest.approx(_STUB_HOME_WIN_PROB)
        assert result["confidence"] > 0.0


class TestRealContextPathEmptyDb:
    """End-to-end: drive the REAL get_prediction_context (mocked DB → empty
    frames) into predict_full and assert the honest stub. No live DB."""

    def test_empty_db_context_yields_honest_stub(self) -> None:
        plugin = MLBDomainPlugin()
        mock_db = MagicMock()
        mock_db.fetch_dataframe.return_value = pd.DataFrame()  # nothing ingested
        plugin._db = mock_db

        meta = _meta()
        ctx = plugin.get_prediction_context(meta)

        # The #1055 fix: context always carries a season (current, since no config).
        assert ctx["season"] == _current_mlb_season()
        # All supporting frames are present-but-empty.
        assert ctx["games_df"].empty

        model, clf = _loaded_stub_model()
        result = model.predict_full(meta.raw_id, meta, **ctx)

        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == 0.0
        assert clf.called is False
