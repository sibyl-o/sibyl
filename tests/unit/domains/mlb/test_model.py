"""Tests for MLB prediction model."""

from __future__ import annotations

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.model import MLBPredictionModel, _normal_cdf


@pytest.fixture
def model() -> MLBPredictionModel:
    return MLBPredictionModel()


def _make_meta(
    contract_type: str,
    team: str = "NYY",
    **extra_kwargs,
) -> ContractMetadata:
    extra: dict = {"team": team, "season": 2026, **extra_kwargs}
    return ContractMetadata(
        domain="mlb",
        contract_type=contract_type,
        raw_id=f"KXMLB-26-{contract_type.upper()}-{team}",
        extra=extra,
    )


class TestNormalCdf:
    def test_median_is_half(self) -> None:
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=1e-9)

    def test_symmetric(self) -> None:
        assert _normal_cdf(1.0) == pytest.approx(1.0 - _normal_cdf(-1.0), abs=1e-9)

    def test_scale_parameter(self) -> None:
        # P(x=2 | loc=2, scale=1) = 0.5
        assert _normal_cdf(2.0, loc=2.0, scale=1.0) == pytest.approx(0.5, abs=1e-9)

    def test_large_positive_approaches_one(self) -> None:
        assert _normal_cdf(10.0) > 0.99

    def test_large_negative_approaches_zero(self) -> None:
        assert _normal_cdf(-10.0) < 0.01


class TestPredictBasic:
    def test_returns_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result, float)

    def test_probability_in_unit_interval(self, model: MLBPredictionModel) -> None:
        for contract_type in ("win", "spread", "total"):
            meta = _make_meta(contract_type, line=1.5, direction="over")
            prob = model.predict(f"KXMLB-26-{contract_type.upper()}-NYY", meta)
            assert 0.0 <= prob <= 1.0, f"Out-of-range probability for {contract_type}: {prob}"

    def test_unloaded_model_returns_half(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        assert model.predict("KXMLB-26-WIN-NYY", meta) == pytest.approx(0.5)


class TestPredictFull:
    def test_returns_dict(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result, dict)

    def test_has_probability_key(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert "probability" in result

    def test_has_confidence_key(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert "confidence" in result

    def test_probability_is_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result["probability"], float)

    def test_confidence_is_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result["confidence"], float)

    def test_unloaded_model_returns_half_zero(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)


class TestFuturesContracts:
    """Futures contracts should always return 0.5 / 0.0 (no model)."""

    def test_world_series_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("world_series")
        result = model.predict_full("KXMLB-26-WS-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_pennant_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("pennant", league="AL")
        result = model.predict_full("KXMLB-26-PENNANT-AL-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_division_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("division", division="ALE")
        result = model.predict_full("KXMLB-26-DIV-ALE-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_futures_returns_half_even_with_model_dir(self) -> None:
        """Futures return 0.5 regardless of whether models are loaded."""
        model = MLBPredictionModel(model_dir="/nonexistent")
        meta = _make_meta("world_series")
        result = model.predict_full("KXMLB-26-WS-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)


class TestLoadMissingDir:
    def test_load_missing_pinned_dir_raises(self) -> None:
        model = MLBPredictionModel(model_dir="/nonexistent/path/that/doesnt/exist")
        with pytest.raises(RuntimeError, match="configured.*not exist"):
            model.load()
        assert not model._loaded

    def test_load_empty_model_dir_is_noop(self) -> None:
        model = MLBPredictionModel(model_dir="")
        model.load()
        assert not model._loaded

    def test_unloaded_after_failed_load(self) -> None:
        model = MLBPredictionModel(model_dir="/nonexistent")
        with pytest.raises(RuntimeError, match="configured.*not exist"):
            model.load()
        # Still not loaded — predict should still return 0.5
        meta = _make_meta("win")
        assert model.predict("KXMLB-26-WIN-NYY", meta) == pytest.approx(0.5)


class TestContractProbability:
    """Unit tests for the _contract_probability dispatch method."""

    def test_win_returns_win_prob_directly(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=0.65,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob == pytest.approx(0.65)

    def test_win_clamped_at_max(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=1.0,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob <= 0.99

    def test_win_clamped_at_min(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=0.0,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob >= 0.01

    def test_spread_covers_when_spread_exceeds_line(self, model: MLBPredictionModel) -> None:
        # home_spread=2.0 >> line=0.0 → high probability of covering
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=2.0,
            total_runs=8.5,
            extra={"line": 0.0},
        )
        assert prob > 0.5

    def test_spread_does_not_cover_when_below_line(self, model: MLBPredictionModel) -> None:
        # home_spread=-2.0, line=0.0 → low probability of covering
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=-2.0,
            total_runs=8.5,
            extra={"line": 0.0},
        )
        assert prob < 0.5

    def test_spread_at_line_is_near_half(self, model: MLBPredictionModel) -> None:
        # home_spread exactly equals line → ~50%
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=1.5,
            total_runs=8.5,
            extra={"line": 1.5},
        )
        assert prob == pytest.approx(0.5, abs=0.01)

    def test_total_over_high_when_total_exceeds_line(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=12.0,
            extra={"line": 8.5, "direction": "over"},
        )
        assert prob > 0.5

    def test_total_under_high_when_total_below_line(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=5.0,
            extra={"line": 8.5, "direction": "under"},
        )
        assert prob > 0.5

    def test_total_over_and_under_complement(self, model: MLBPredictionModel) -> None:
        p_over = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=9.0,
            extra={"line": 8.5, "direction": "over"},
        )
        p_under = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=9.0,
            extra={"line": 8.5, "direction": "under"},
        )
        assert p_over + p_under == pytest.approx(1.0, abs=0.01)

    def test_unknown_type_returns_half(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "world_series",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob == pytest.approx(0.5)

    def test_probability_always_in_bounds(self, model: MLBPredictionModel) -> None:
        for contract_type in ("win", "spread", "total"):
            extra = {"line": 8.5, "direction": "over"}
            prob = model._contract_probability(
                contract_type,
                home_win_prob=0.5,
                home_spread=0.0,
                total_runs=8.5,
                extra=extra,
            )
            assert 0.01 <= prob <= 0.99, f"Out of bounds for {contract_type}: {prob}"


class TestUnload:
    def test_unload_clears_state(self, model: MLBPredictionModel) -> None:
        model._loaded = True
        model._win_prob_model = object()
        model._spread_model = object()
        model._total_model = object()
        model._feature_names = ["f1", "f2"]

        model.unload()

        assert not model._loaded
        assert model._win_prob_model is None
        assert model._spread_model is None
        assert model._total_model is None
        assert model._feature_names is None


class TestServeGameRowAugmentation:
    """P0 serve-starvation fix: predict-time games_df lookup fills the game
    fields the trainer had (starter ids, day_night, series state) but the
    serve context never supplied — 16 features incl. #1 starter_era_diff
    were structurally NaN at every live predict."""

    @staticmethod
    def _games_df():
        return pd.DataFrame(
            {
                "game_date": ["2026-07-11", "2026-07-11", "2026-07-11"],
                "home_team": ["TEX", "TEX", "NYY"],
                "away_team": ["HOU", "HOU", "BOS"],
                "home_score": [5.0, None, None],  # game 1 of the DH played
                "away_score": [3.0, None, None],
                "home_starter_id": [677958, 615698, 571945],
                "away_starter_id": [663567, 686613, 693645],
                "day_night": ["D", "N", "N"],
                "doubleheader": ["Y", "Y", "N"],
                "game_number": [1, 2, 1],
                "series_game_number": [2, 3, 1],
                "series_length": [4, 4, 3],
            }
        )

    def _model(self):
        return MLBPredictionModel(model_dir="")

    def test_fills_starters_and_situational_fields(self):
        model = self._model()
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["home_starter_id"] == 571945
        assert game["away_starter_id"] == 693645
        assert game["day_night"] == "N"
        assert game["series_game_number"] == 1
        assert game["series_length"] == 3

    def test_caller_context_wins(self):
        model = self._model()
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "game_date": "2026-07-11",
            "home_starter_id": 999999,  # caller-supplied
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["home_starter_id"] == 999999
        assert game["away_starter_id"] == 693645

    def test_doubleheader_prefers_unplayed_row(self):
        model = self._model()
        game = {
            "home_team": "TEX",
            "away_team": "HOU",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        # Game 1 already played (scores present) → the unplayed game-2 row.
        assert game["home_starter_id"] == 615698
        assert game["day_night"] == "N"

    def test_no_matching_row_is_fail_soft(self):
        model = self._model()
        game = {
            "home_team": "SEA",
            "away_team": "TBR",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["home_starter_id"] is None  # unchanged, no raise

    def test_empty_or_missing_games_df_is_noop(self):
        model = self._model()
        game = {"home_team": "NYY", "away_team": "BOS", "game_date": "2026-07-11"}
        model._augment_game_from_games_df(dict(game), None)
        model._augment_game_from_games_df(dict(game), pd.DataFrame())

    def test_warn_once_then_debug(self, caplog):
        import logging as _logging

        model = self._model()
        game = {
            "home_team": "SEA",
            "away_team": "TBR",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        with caplog.at_level(_logging.WARNING, logger="sibyl.domains.mlb.model"):
            model._augment_game_from_games_df(dict(game), self._games_df())
            model._augment_game_from_games_df(dict(game), self._games_df())
        warnings = [r for r in caplog.records if r.levelno == _logging.WARNING]
        assert len(warnings) == 1  # first WARN, repeat demoted to DEBUG

    def test_caller_day_night_never_overwritten(self):
        # Panel round: "N" must not be a universal sentinel — a deliberate
        # caller day_night survives even when the row disagrees.
        model = self._model()
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": "D",
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["day_night"] == "D"  # row says "N"; caller wins

    def test_doubleheader_caller_game_number_disambiguates(self):
        # A deliberate game_number=1 selects the PLAYED game-1 row (in-play
        # prediction), not the unplayed game-2 row.
        model = self._model()
        game = {
            "home_team": "TEX",
            "away_team": "HOU",
            "game_date": "2026-07-11",
            "home_starter_id": None,
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 2,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["home_starter_id"] == 615698  # game-2 row
        assert game["game_number"] == 2

    def test_nan_valued_field_treated_as_unset(self):
        # Panel round: float("nan") in the game dict must count as unset
        # (NaN != NaN would silently skip the fill).
        model = self._model()
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "game_date": "2026-07-11",
            "home_starter_id": float("nan"),
            "away_starter_id": None,
            "day_night": None,
            "doubleheader": "N",
            "game_number": 1,
            "series_game_number": None,
            "series_length": None,
        }
        model._augment_game_from_games_df(game, self._games_df())
        assert game["home_starter_id"] == 571945


class TestStarvationGuard:
    """The 2026-07-13 fake-confidence fix: a mostly-NaN feature vector must yield
    honest confidence=0.0, not a fake-confident neutral that trades real capital."""

    def _loaded_model(self, monkeypatch, feature_dict):
        from sibyl.domains.mlb import model as mlb_model

        m = mlb_model.MLBPredictionModel()
        m._loaded = True
        m._feature_names = [f"f{i}" for i in range(10)]
        # a fake win-prob model that WOULD emit a fake-confident ~0.51 if reached
        import numpy as np

        class _FakeXGB:
            def predict_proba(self, X):
                return np.array([[0.49, 0.51]])

            def predict(self, X):
                return np.array([0.0])

        m._win_prob_model = _FakeXGB()
        m._spread_model = _FakeXGB()
        m._total_model = _FakeXGB()
        m._spread_std = 4.5  # → fake confidence max(0.1, 1-4.5/10)=0.55 if extracted
        monkeypatch.setattr(m, "_extract_features", lambda game, ctx: dict(feature_dict))
        return m

    def _predict(self, model):
        from sibyl.domains.base import ContractMetadata

        meta = ContractMetadata(
            domain="mlb",
            contract_type="win",
            raw_id="KXMLBGAME-26JUL131945NYYBOS-NYY",
            extra={"home_team": "BOS", "away_team": "NYY", "game_date": "2026-07-13"},
        )
        import pandas as pd

        ctx = {
            "home_team": "BOS",
            "away_team": "NYY",
            "game_date": "2026-07-13",
            "games_df": pd.DataFrame({"game_date": ["2026-07-01"]}),
        }
        return model.predict_full(meta.raw_id, meta, **ctx)

    def test_starved_vector_yields_zero_confidence(self, monkeypatch):
        # 1 of 10 features present → 90% NaN → starved → honest conf=0.0.
        model = self._loaded_model(monkeypatch, {"f0": 1.0})
        result = self._predict(model)
        assert result["confidence"] == 0.0
        assert result["probability"] == 0.5  # no-edge stub, not fake 0.51

    def test_healthy_vector_keeps_real_confidence(self, monkeypatch):
        # all 10 features present → 0% NaN → NOT starved → real (non-zero) conf.
        healthy = {f"f{i}": 1.0 for i in range(10)}
        model = self._loaded_model(monkeypatch, healthy)
        result = self._predict(model)
        assert result["confidence"] > 0.0
