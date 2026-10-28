"""Tests for NFL walk-forward backtesting harness."""

from __future__ import annotations

import logging
import math
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.backtesting.winprob import WalkForwardDeadline
from sibyl.domains.nfl.backtest import (
    BacktestReport,
    GamePrediction,
    NFLBacktester,
    SeasonReport,
    _brier_score,
    _log_loss,
    _normal_cdf,
    _safe_float,
)
from sibyl.domains.nfl.spread_convention import SpreadConventionError
from unit.domains.nfl.test_spread_convention import REAL_GAMES, load_v2_2025

# ============================================================
# Helper functions
# ============================================================


class TestNormalCDF:
    def test_at_zero(self):
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=0.001)

    def test_positive(self):
        assert _normal_cdf(2.0) > 0.95

    def test_negative(self):
        assert _normal_cdf(-2.0) < 0.05

    def test_with_loc_scale(self):
        # CDF of 10 in N(10, 5) should be 0.5
        assert _normal_cdf(10.0, loc=10.0, scale=5.0) == pytest.approx(0.5, abs=0.001)


class TestBrierScore:
    def test_perfect_predictions(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([1.0, 0.0, 1.0, 0.0])
        assert _brier_score(y_true, y_pred) == pytest.approx(0.0, abs=1e-10)

    def test_worst_predictions(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([0.0, 1.0, 0.0, 1.0])
        assert _brier_score(y_true, y_pred) == pytest.approx(1.0, abs=1e-10)

    def test_uniform_predictions(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([0.5, 0.5, 0.5, 0.5])
        assert _brier_score(y_true, y_pred) == pytest.approx(0.25, abs=1e-10)


class TestLogLoss:
    def test_good_predictions(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([0.9, 0.1, 0.9, 0.1])
        assert _log_loss(y_true, y_pred) < 0.2

    def test_bad_predictions(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([0.1, 0.9, 0.1, 0.9])
        assert _log_loss(y_true, y_pred) > 2.0

    def test_clips_extreme_values(self):
        """Should not crash on 0.0 or 1.0 predictions."""
        y_true = np.array([1, 0])
        y_pred = np.array([0.0, 1.0])
        result = _log_loss(y_true, y_pred)
        assert math.isfinite(result)


class TestSafeFloat:
    def test_valid_float(self):
        assert _safe_float(3.14) == 3.14

    def test_int(self):
        assert _safe_float(42) == 42.0

    def test_none(self):
        assert _safe_float(None) is None

    def test_nan(self):
        assert _safe_float(float("nan")) is None

    def test_string(self):
        assert _safe_float("not a number") is None

    def test_string_number(self):
        assert _safe_float("3.14") == 3.14


# ============================================================
# GamePrediction
# ============================================================


def _make_prediction(**overrides) -> GamePrediction:
    """Create a GamePrediction with sensible defaults.

    The default game is made up, and its id says so: a real-looking nflverse id
    (``{season}_{week}_{away}_{home}``) would name a game that never happened. Tests that
    pin the convention use real games (``REAL_GAMES``, the v2-2025 fixture).
    ``spread_close`` is nflverse (expected home margin, + = home favored), so the default
    3.0 is "KC -3".
    """
    defaults = {
        "game_id": "toy-KC-home-BUF-away",
        "season": 2025,
        "week": 1,
        "home_team": "KC",
        "away_team": "BUF",
        "predicted_spread": 3.0,
        "predicted_total": 48.0,
        "predicted_win_prob": 0.6,
        "spread_std": 13.5,
        "total_std": 13.1,
        "home_score": 27,
        "away_score": 20,
        "spread_close": 3.0,
        "total_close": 47.5,
    }
    defaults.update(overrides)
    return GamePrediction(**defaults)


class TestGamePrediction:
    def test_actual_spread(self):
        p = _make_prediction(home_score=27, away_score=20)
        assert p.actual_spread == 7.0

    def test_actual_total(self):
        p = _make_prediction(home_score=27, away_score=20)
        assert p.actual_total == 47.0

    def test_home_won(self):
        assert _make_prediction(home_score=27, away_score=20).home_won is True
        assert _make_prediction(home_score=17, away_score=24).home_won is False

    def test_spread_prob(self):
        p = _make_prediction(predicted_spread=3.0, spread_close=3.0, spread_std=13.5)
        prob = p.spread_prob
        assert prob is not None
        # Model says home wins by 3; spread_close +3 (nflverse: home favored by 3)
        # edge = predicted_spread - spread_close = 0 → CDF(0) = 0.5
        assert prob == pytest.approx(0.5, abs=1e-9)

    def test_spread_prob_favors_the_side_the_model_likes(self):
        # Model: home by 3. Line: home is a 3-point underdog (away favored by 3).
        p = _make_prediction(predicted_spread=3.0, spread_close=-3.0, spread_std=13.5)
        assert p.spread_prob == pytest.approx(_normal_cdf(6.0 / 13.5), abs=1e-12)
        assert p.spread_prob > 0.5

    def test_spread_prob_no_line(self):
        p = _make_prediction(spread_close=None)
        assert p.spread_prob is None

    def test_home_covered(self):
        # Home won by 7, spread_close +3: 7 - 3 = 4 > 0 → covered
        p = _make_prediction(home_score=27, away_score=20, spread_close=3.0)
        assert p.home_covered is True

    def test_home_not_covered(self):
        # Home won by 1, spread_close +3: 1 - 3 = -2 < 0 → not covered
        p = _make_prediction(home_score=21, away_score=20, spread_close=3.0)
        assert p.home_covered is False

    @pytest.mark.parametrize(
        ("game_id", "home", "away", "line", "home_ml", "away_ml", "covered"), REAL_GAMES
    )
    def test_home_covered_on_real_games(self, game_id, home, away, line, home_ml, away_ml, covered):
        # Includes the push 2025_12_PIT_CHI (CHI -3, won 31-28): neither cover nor loss.
        p = _make_prediction(game_id=game_id, home_score=home, away_score=away, spread_close=line)
        assert p.home_covered is covered

    def test_total_over_prob(self):
        p = _make_prediction(predicted_total=50.0, total_close=47.5, total_std=13.1)
        prob = p.total_over_prob
        assert prob is not None
        # Model says 50, line 47.5 → should be slightly over 50%
        assert prob > 0.5

    def test_total_went_over(self):
        # Total: 27 + 20 = 47, line 47.5 → did NOT go over
        p = _make_prediction(home_score=27, away_score=20, total_close=47.5)
        assert p.total_went_over is False

    def test_total_went_over_true(self):
        p = _make_prediction(home_score=30, away_score=24, total_close=47.5)
        assert p.total_went_over is True


# ============================================================
# SeasonReport
# ============================================================


class TestSeasonReport:
    def test_summary_line(self):
        report = SeasonReport(
            season=2025,
            n_games=272,
            predictions=[],
            win_accuracy=0.629,
            win_brier=0.234,
            spread_mae=10.5,
            spread_ats_accuracy=0.52,
            spread_clv=0.5,
            roi_half_kelly=0.03,
        )
        line = report.summary_line()
        assert "2025" in line
        assert "272g" in line
        assert "62.9%" in line


# ============================================================
# BacktestReport
# ============================================================


class TestBacktestReport:
    def test_summary_with_predictions(self):
        preds = [
            _make_prediction(home_score=27, away_score=20, predicted_win_prob=0.7),
            _make_prediction(home_score=17, away_score=24, predicted_win_prob=0.3),
        ]
        sr = SeasonReport(season=2025, n_games=2, predictions=preds)
        report = BacktestReport(
            season_reports=[sr],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.summary()
        assert "Backtest Report" in text
        assert "2 games" in text or "2g" in text

    def test_summary_empty(self):
        report = BacktestReport(
            season_reports=[],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.summary()
        assert "No predictions" in text

    def test_all_predictions(self):
        p1 = _make_prediction(game_id="g1")
        p2 = _make_prediction(game_id="g2")
        sr1 = SeasonReport(season=2024, n_games=1, predictions=[p1])
        sr2 = SeasonReport(season=2025, n_games=1, predictions=[p2])
        report = BacktestReport(
            season_reports=[sr1, sr2],
            train_start=2022,
            min_train_seasons=2,
        )
        assert len(report.all_predictions) == 2


class TestCalibrationAnalysis:
    def test_calibration_error_empty(self):
        report = BacktestReport(
            season_reports=[],
            train_start=2022,
            min_train_seasons=2,
        )
        assert report.calibration_error() == 0.0

    def test_calibration_error_well_calibrated(self):
        """Predictions matching actuals → low ECE."""
        # 50 games where ~60% predicted → ~60% actually won
        preds = []
        for i in range(50):
            won = i < 30  # 60% home wins
            preds.append(
                _make_prediction(
                    home_score=27 if won else 17,
                    away_score=20 if won else 24,
                    predicted_win_prob=0.6,
                )
            )
        sr = SeasonReport(season=2025, n_games=50, predictions=preds)
        report = BacktestReport(
            season_reports=[sr],
            train_start=2022,
            min_train_seasons=2,
        )
        # ECE should be low since predicted ≈ observed
        assert report.calibration_error() < 0.1

    def test_calibration_analysis_text(self):
        preds = [
            _make_prediction(home_score=27, away_score=20, predicted_win_prob=0.7),
            _make_prediction(home_score=17, away_score=24, predicted_win_prob=0.3),
        ]
        sr = SeasonReport(season=2025, n_games=2, predictions=preds)
        report = BacktestReport(
            season_reports=[sr],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.calibration_analysis()
        assert "Calibration Analysis" in text
        assert "ECE:" in text

    def test_calibration_analysis_empty(self):
        report = BacktestReport(
            season_reports=[],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.calibration_analysis()
        assert "No predictions" in text


class TestKellyAnalysis:
    def test_kelly_analysis_text(self):
        sr = SeasonReport(
            season=2025,
            n_games=100,
            predictions=[],
            roi_quarter_kelly=0.02,
            roi_half_kelly=0.04,
            roi_full_kelly=0.01,
        )
        report = BacktestReport(
            season_reports=[sr],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.kelly_analysis()
        assert "Kelly Fraction Analysis" in text
        assert "2025" in text
        assert "Recommendation" in text

    def test_kelly_analysis_empty(self):
        report = BacktestReport(
            season_reports=[],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.kelly_analysis()
        assert "No seasons" in text

    def test_kelly_recommends_best_sharpe(self):
        """With consistent positive ½K and volatile full Kelly, should prefer ½K."""
        sr1 = SeasonReport(
            season=2024,
            n_games=100,
            predictions=[],
            roi_quarter_kelly=0.01,
            roi_half_kelly=0.05,
            roi_full_kelly=0.10,
        )
        sr2 = SeasonReport(
            season=2025,
            n_games=100,
            predictions=[],
            roi_quarter_kelly=0.01,
            roi_half_kelly=0.04,
            roi_full_kelly=-0.15,
        )
        report = BacktestReport(
            season_reports=[sr1, sr2],
            train_start=2022,
            min_train_seasons=2,
        )
        text = report.kelly_analysis()
        # ½K has consistent positive returns; full K has high variance
        assert "50% Kelly" in text or "25% Kelly" in text  # Either conservative choice


# ============================================================
# NFLBacktester
# ============================================================


@pytest.fixture
def mock_db() -> MagicMock:
    db = MagicMock()
    db.fetch_all = MagicMock(
        return_value=[
            (2022,),
            (2023,),
            (2024,),
            (2025,),
        ]
    )
    return db


class TestAvailableSeasons:
    def test_fetches_seasons(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        seasons = bt._available_seasons()
        assert seasons == [2022, 2023, 2024, 2025]

    def test_empty_database(self):
        db = MagicMock()
        db.fetch_all = MagicMock(return_value=[])
        bt = NFLBacktester(db)
        assert bt._available_seasons() == []


class TestRunValidation:
    def test_no_seasons_raises(self):
        db = MagicMock()
        db.fetch_all = MagicMock(return_value=[])
        bt = NFLBacktester(db)
        with pytest.raises(ValueError, match="No completed seasons"):
            bt.run()

    def test_no_test_seasons_raises(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        with pytest.raises(ValueError, match="No test seasons"):
            bt.run(train_start=2025, min_train_seasons=3)


class TestComputeMetrics:
    def test_win_accuracy(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        predictions = [
            _make_prediction(home_score=27, away_score=20, predicted_win_prob=0.7),
            _make_prediction(home_score=17, away_score=24, predicted_win_prob=0.3),
            _make_prediction(home_score=24, away_score=20, predicted_win_prob=0.6),
            _make_prediction(home_score=10, away_score=30, predicted_win_prob=0.8),  # Wrong
        ]
        report = bt._compute_metrics(2025, predictions)
        assert report.win_accuracy == 0.75  # 3/4 correct
        assert report.n_games == 4

    def test_spread_metrics(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        predictions = [
            _make_prediction(
                predicted_spread=3.0,
                home_score=27,
                away_score=20,
                spread_close=-3.0,
            ),
        ]
        report = bt._compute_metrics(2025, predictions)
        # Actual spread: 7, predicted: 3 → MAE = 4
        assert report.spread_mae == pytest.approx(4.0, abs=0.1)
        assert report.spread_rmse > 0

    def test_total_metrics(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        predictions = [
            _make_prediction(
                predicted_total=48.0,
                home_score=27,
                away_score=20,
                total_close=47.5,
            ),
        ]
        report = bt._compute_metrics(2025, predictions)
        # Actual total: 47, predicted: 48 → MAE = 1
        assert report.total_mae == pytest.approx(1.0, abs=0.1)

    def test_calibration_bins(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        predictions = [
            _make_prediction(predicted_win_prob=p, home_score=27, away_score=20)
            for p in [0.6, 0.7, 0.8, 0.9]
        ]
        report = bt._compute_metrics(2025, predictions)
        assert len(report.calibration_bins) == 10
        # All predictions are in the 0.5-1.0 range, so lower bins should be empty
        for pred_mean, obs_freq, count in report.calibration_bins[:5]:
            assert count == 0

    def test_empty_predictions(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        report = bt._compute_metrics(2025, [])
        assert report.n_games == 0
        assert report.win_accuracy == 0.0


class TestKellyROI:
    def test_no_predictions(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        assert bt._kelly_roi([], fraction=0.5) == 0.0

    def test_profitable_bets(self, mock_db: MagicMock):
        """Model with strong edge should be profitable."""
        bt = NFLBacktester(mock_db)
        # All predictions: model says 70% → big edge vs 50% breakeven
        # And all home teams cover
        predictions = [
            _make_prediction(
                predicted_spread=7.0,
                spread_close=-3.0,
                spread_std=13.5,
                home_score=27,
                away_score=20,
            )
            for _ in range(20)
        ]
        roi = bt._kelly_roi(predictions, fraction=0.5)
        assert roi > 0.0  # Should be profitable

    def test_no_edge_no_bets(self, mock_db: MagicMock):
        """Model at exactly fair odds should not bet."""
        bt = NFLBacktester(mock_db)
        # predicted_spread = 0, spread_close = 0 → spread_prob = 0.5
        # 0.5 - 0.9773 < 0 → no edge → no bets
        predictions = [
            _make_prediction(
                predicted_spread=0.0,
                spread_close=0.0,
                spread_std=13.5,
                home_score=20,
                away_score=17,
            )
        ]
        roi = bt._kelly_roi(predictions, fraction=0.5)
        assert roi == 0.0

    def test_no_closing_line(self, mock_db: MagicMock):
        bt = NFLBacktester(mock_db)
        predictions = [_make_prediction(spread_close=None)]
        roi = bt._kelly_roi(predictions, fraction=0.5)
        assert roi == 0.0


class TestCalibrationBins:
    def test_10_bins(self):
        y_true = np.array([1, 0, 1, 1, 0, 0, 1, 0, 1, 1])
        y_pred = np.array([0.9, 0.1, 0.8, 0.7, 0.3, 0.2, 0.85, 0.15, 0.65, 0.95])
        bins = NFLBacktester._calibration_bins(y_true, y_pred)
        assert len(bins) == 10
        # Verify structure
        for pred_mean, obs_freq, count in bins:
            assert 0.0 <= pred_mean <= 1.0
            assert 0.0 <= obs_freq <= 1.0
            assert count >= 0

    def test_all_same_prediction(self):
        y_true = np.array([1, 0, 1, 0])
        y_pred = np.array([0.5, 0.5, 0.5, 0.5])
        bins = NFLBacktester._calibration_bins(y_true, y_pred)
        # All predictions in one bin
        total = sum(c for _, _, c in bins)
        assert total == 4


# ============================================================
# Integration (with mocks)
# ============================================================


class TestRunIntegration:
    @patch("sibyl.domains.nfl.model.NFLPredictionModel")
    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_full_walk_forward(
        self,
        mock_trainer_cls: MagicMock,
        mock_model_cls: MagicMock,
        mock_db: MagicMock,
    ):
        """Test full walk-forward with mocked trainer and model."""
        # Trainer returns metrics
        mock_trainer = MagicMock()
        mock_trainer.train.return_value = {
            "spread_mae": 10.0,
            "win_accuracy": 0.60,
        }
        mock_trainer_cls.return_value = mock_trainer

        # Model returns predictions
        mock_model = MagicMock()
        mock_model._loaded = True
        mock_model.predict_full.return_value = {
            "home_spread": 3.0,
            "total_points": 48.0,
            "home_win_probability": 0.65,
            "spread_std": 13.5,
            "total_std": 13.1,
        }
        mock_model_cls.return_value = mock_model

        # Test games
        test_df = pd.DataFrame(
            [
                {
                    "game_id": "toy-KC-home-BUF-away",
                    "season": 2025,
                    "week": 1,
                    "home_team": "KC",
                    "away_team": "BUF",
                    "home_score": 27,
                    "away_score": 20,
                    "spread_close": -3.0,
                    "total_close": 47.5,
                },
                {
                    "game_id": "toy-DET-home-SF-away",
                    "season": 2025,
                    "week": 1,
                    "home_team": "DET",
                    "away_team": "SF",
                    "home_score": 14,
                    "away_score": 24,
                    "spread_close": 2.5,
                    "total_close": 49.0,
                },
            ]
        )
        mock_db.fetch_dataframe = MagicMock(return_value=test_df)

        bt = NFLBacktester(mock_db)
        report = bt.run(
            train_start=2022,
            test_seasons=[2025],
            min_train_seasons=2,
        )

        assert len(report.season_reports) == 1
        sr = report.season_reports[0]
        assert sr.season == 2025
        assert sr.n_games == 2
        assert 0.0 <= sr.win_accuracy <= 1.0
        assert sr.spread_mae > 0
        assert sr.total_mae > 0

        # Trainer should have been called with correct seasons
        mock_trainer.train.assert_called_once()
        call_args = mock_trainer.train.call_args
        assert 2025 in call_args.kwargs.get("seasons", call_args.args[0] if call_args.args else [])


# ============================================================
# Real predictions: Game Outcome v2 on the 2025 season
# ============================================================


def _v2_predictions(game_types: set[str] | None = None) -> list[GamePrediction]:
    """GamePredictions built from the v2-2025 fixture exactly as _predict_games builds them."""
    return [
        GamePrediction(
            game_id=r["game_id"],
            season=int(r["season"]),
            week=int(r["week"]),
            home_team=r["home_team"],
            away_team=r["away_team"],
            predicted_spread=float(r["pred_home_spread"]),
            predicted_total=float(r["pred_total"]),
            predicted_win_prob=float(r["pred_home_win_prob"]),
            spread_std=float(r["spread_std"]),
            total_std=float(r["total_std"]),
            home_score=int(r["home_score"]),
            away_score=int(r["away_score"]),
            spread_close=_safe_float(r["spread_close"]),
            total_close=_safe_float(r["total_close"]),
        )
        for r in load_v2_2025()
        if game_types is None or r["game_type"] in game_types
    ]


class TestV2Season2025:
    """The grading that `sibyl backtest nfl` prints, on real model output and real lines.

    The same predictions graded with the sportsbook rule this module used until
    2026-10-25 read 201/272 = 73.9% ATS on the regular season (213/285 = 74.7% on all
    games), "CLV" +4.12 and a half-Kelly bankroll x15,873. nfl-analytics'
    market_benchmark, which shares no code with this module, grades them 131-140-1.
    """

    def test_regular_season_against_the_spread(self, mock_db: MagicMock):
        preds = _v2_predictions({"REG"})
        report = NFLBacktester(mock_db)._compute_metrics(2025, preds)
        graded = [p for p in preds if p.home_covered is not None]
        wins = sum((p.spread_prob >= 0.5) == p.home_covered for p in graded)
        assert (report.n_games, len(graded), wins) == (272, 271, 131)
        assert report.spread_ats_accuracy == pytest.approx(131 / 271)
        # The one push is 2025_12_PIT_CHI, which the old rule graded as a home cover.
        assert [p.game_id for p in preds if p.home_covered is None] == ["2025_12_PIT_CHI"]

    def test_all_games_against_the_spread(self, mock_db: MagicMock):
        preds = _v2_predictions()
        report = NFLBacktester(mock_db)._compute_metrics(2025, preds)
        assert report.n_games == 285
        assert report.spread_ats_accuracy == pytest.approx(139 / 284)

    def test_edge_and_kelly(self, mock_db: MagicMock):
        preds = _v2_predictions({"REG"})
        report = NFLBacktester(mock_db)._compute_metrics(2025, preds)
        graded = [p for p in preds if p.home_covered is not None]
        mean_edge = sum(p.predicted_spread - p.spread_close for p in graded) / len(graded)
        assert report.spread_clv == pytest.approx(mean_edge)
        assert report.spread_clv == pytest.approx(1.112, abs=5e-4)
        # A model with no edge loses at -110; graded correctly, every fraction loses.
        assert report.roi_half_kelly == pytest.approx(-0.8769, abs=5e-4)
        assert report.roi_quarter_kelly < 0 and report.roi_full_kelly < 0
        assert "ATS=48.3%" in report.summary_line()
        assert "edge=+1.1" in report.summary_line()

    def test_the_old_rule_reproduces_the_retracted_number(self):
        # Counterfactual, computed inline: the rule backtest.py used before 2026-10-25.
        preds = _v2_predictions({"REG"})
        old = sum(
            ((p.predicted_spread + p.spread_close) >= 0)  # sign-ok: the old rule, on purpose
            == ((p.actual_spread + p.spread_close) > 0)  # sign-ok: the old rule, on purpose
            for p in preds
        )
        assert (old, len(preds)) == (201, 272)


class TestLineConventionGuard:
    """The backtest refuses to grade a test season whose lines are not nflverse."""

    @staticmethod
    def _season(negate: bool = False) -> pd.DataFrame:
        """The fixture's 272 regular-season games as _fetch_test_games returns them."""
        sign = -1.0 if negate else 1.0
        return pd.DataFrame(
            [
                {
                    "game_id": r["game_id"],
                    "season": int(r["season"]),
                    "week": int(r["week"]),
                    "home_team": r["home_team"],
                    "away_team": r["away_team"],
                    "home_score": int(r["home_score"]),
                    "away_score": int(r["away_score"]),
                    "spread_close": sign * float(r["spread_close"]),
                    "total_close": float(r["total_close"]),
                    "home_moneyline": float(r["home_moneyline"]),
                    "away_moneyline": float(r["away_moneyline"]),
                }
                for r in load_v2_2025()
                if r["game_type"] == "REG"
            ]
        )

    def test_the_real_season_passes_quietly(self, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.nfl.backtest"):
            NFLBacktester._check_line_convention(2025, self._season())
        assert caplog.records == []

    def test_negated_lines_are_refused(self):
        # 271 of the 272 games are decided (2025_10_PHI_GB is -110/-110).
        with pytest.raises(SpreadConventionError, match="only 0 of 271 games"):
            NFLBacktester._check_line_convention(2025, self._season(negate=True))

    def test_without_moneylines_it_warns_and_grades(self, caplog: pytest.LogCaptureFixture):
        season = self._season().drop(columns=["home_moneyline", "away_moneyline"])
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.nfl.backtest"):
            NFLBacktester._check_line_convention(2025, season)
        assert "only 0 games have a nonzero line and two valid moneylines" in caplog.text
        assert "too few to check that spread_close is nflverse" in caplog.text

    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_run_refuses_before_training(self, mock_trainer_cls: MagicMock, mock_db: MagicMock):
        mock_db.fetch_dataframe = MagicMock(return_value=self._season(negate=True))
        with pytest.raises(SpreadConventionError):
            NFLBacktester(mock_db).run(train_start=2022, test_seasons=[2025], min_train_seasons=2)
        mock_trainer_cls.assert_not_called()

    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_run_checks_every_season_before_the_first_fold_trains(
        self, mock_trainer_cls: MagicMock, mock_db: MagicMock
    ):
        # The first fold gets the fixture's real 2025 regular season, the second the same
        # lines negated (constructed), as a negation in the current season's ingest would
        # leave them. Checked fold by fold, the first fold trained before the refusal.
        real, negated = self._season(), self._season(negate=True)
        mock_db.fetch_dataframe = MagicMock(
            side_effect=lambda query, params: real if params == (2025,) else negated
        )
        with pytest.raises(SpreadConventionError, match="season 2026: .* only 0 of 271 games"):
            NFLBacktester(mock_db).run(
                train_start=2022, test_seasons=[2025, 2026], min_train_seasons=2
            )
        mock_trainer_cls.assert_not_called()

    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_an_earlier_bad_season_is_refused_too(
        self, mock_trainer_cls: MagicMock, mock_db: MagicMock
    ):
        # The reverse order: the negated lines (constructed) as the FIRST fold, the real
        # 2025 lines as the second. A check of only the last fold's season would pass it.
        real, negated = self._season(), self._season(negate=True)
        mock_db.fetch_dataframe = MagicMock(
            side_effect=lambda query, params: negated if params == (2025,) else real
        )
        with pytest.raises(SpreadConventionError, match="season 2025: .* only 0 of 271 games"):
            NFLBacktester(mock_db).run(
                train_start=2022, test_seasons=[2025, 2026], min_train_seasons=2
            )
        mock_trainer_cls.assert_not_called()

    def test_the_query_reads_both_moneylines(self, mock_db: MagicMock):
        mock_db.fetch_dataframe = MagicMock(return_value=self._season())
        NFLBacktester(mock_db)._fetch_test_games(2025)
        query = mock_db.fetch_dataframe.call_args.args[0]
        assert "home_moneyline" in query and "away_moneyline" in query


class TestEmptyTestSeason:
    """A test season without completed games (a future one) gets a 0-game report and no fold.

    Until 2026-10-25 every fold trained first, and on such a season the trainer raised
    "Validation set is empty" and aborted the whole run.
    """

    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_it_trains_nothing(self, mock_trainer_cls: MagicMock, mock_db: MagicMock):
        mock_db.fetch_dataframe = MagicMock(return_value=pd.DataFrame())
        report = NFLBacktester(mock_db).run(
            train_start=2022, test_seasons=[2026], min_train_seasons=2
        )
        assert [(r.season, r.n_games) for r in report.season_reports] == [(2026, 0)]
        mock_trainer_cls.assert_not_called()

    @patch("sibyl.domains.nfl.model.NFLPredictionModel")
    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_the_sweep_goes_on_past_it(
        self, mock_trainer_cls: MagicMock, mock_model_cls: MagicMock, mock_db: MagicMock
    ):
        mock_model = MagicMock()
        mock_model._loaded = True
        mock_model.predict_full.return_value = {
            "home_spread": 3.0,
            "total_points": 48.0,
            "home_win_probability": 0.6,
            "spread_std": 13.5,
            "total_std": 13.1,
        }
        mock_model_cls.return_value = mock_model
        real = TestLineConventionGuard._season()  # the fixture's real 2025 regular season
        mock_db.fetch_dataframe = MagicMock(
            side_effect=lambda query, params: real if params == (2025,) else pd.DataFrame()
        )
        report = NFLBacktester(mock_db).run(
            train_start=2022, test_seasons=[2025, 2026], min_train_seasons=2
        )
        assert [(r.season, r.n_games) for r in report.season_reports] == [(2025, 272), (2026, 0)]
        assert mock_trainer_cls.call_count == 1


class TestDeadline:
    """The per-fold wall-clock budget (OPS #2306), as tests/unit/domains/mlb pins it for MLB.

    A sweep that outruns ``max_runtime_seconds`` raises TimeoutError between folds, so the
    autopilot records ``backtest_timeout`` instead of being killed mid-sweep.
    """

    @patch("sibyl.domains.nfl.model.NFLPredictionModel")
    @patch("sibyl.domains.nfl.trainer.NFLModelTrainer")
    def test_run_raises_timeout_between_folds(
        self, mock_trainer_cls: MagicMock, mock_model_cls: MagicMock, mock_db: MagicMock
    ):
        mock_model = MagicMock()
        mock_model._loaded = True
        mock_model.predict_full.return_value = {
            "home_spread": 3.0,
            "total_points": 48.0,
            "home_win_probability": 0.6,
            "spread_std": 13.5,
            "total_std": 13.1,
        }
        mock_model_cls.return_value = mock_model
        mock_db.fetch_dataframe = MagicMock(return_value=TestLineConventionGuard._season())
        # The injected clock's ticks: construction (0), the first fold's check (0, within the
        # 1800 s budget, so the fold runs), the second fold's check (10_000: over, raise).
        ticks = iter([0.0, 0.0, 10_000.0])

        def deadline(budget: float | None) -> WalkForwardDeadline:
            return WalkForwardDeadline(budget, clock=lambda: next(ticks, 10_000.0))

        with patch("sibyl.domains.nfl.backtest.WalkForwardDeadline", deadline):
            with pytest.raises(TimeoutError, match="exceeded its 1800s .* after 1 completed fold"):
                NFLBacktester(mock_db).run(
                    train_start=2022,
                    test_seasons=[2024, 2025],
                    min_train_seasons=2,
                    max_runtime_seconds=1800,
                )
        assert mock_trainer_cls.call_count == 1
