"""Tests for sibyl.domains.mlb.backtest.MLBBacktester (F11.mlb).

Exercises the DB-agnostic logic (season discovery, test-game fetch, the
predict loop's leakage-safe slicing + metadata) plus a fully-mocked run()
that never touches PostgreSQL or trains a model.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.mlb.backtest import MLBBacktester


class _FakeDB:
    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def fetch_dataframe(self, query: str, params=None) -> pd.DataFrame:  # noqa: ANN001
        for key, df in self._frames.items():
            if key in query:
                return df
        return pd.DataFrame()


def test_available_seasons() -> None:
    db = _FakeDB({"DISTINCT season": pd.DataFrame({"season": [2021, 2022, 2023]})})
    assert MLBBacktester(db)._available_seasons() == [2021, 2022, 2023]


def test_available_seasons_empty() -> None:
    assert MLBBacktester(_FakeDB({}))._available_seasons() == []


def test_predict_games_slices_and_maps() -> None:
    support = pd.DataFrame(
        {
            "game_date": [date(2023, 4, 1), date(2023, 4, 5), date(2023, 4, 10)],
            "home_team": ["A", "B", "C"],
            "away_team": ["D", "E", "F"],
        }
    )
    supporting = {"games_df": support, "pitching_df": pd.DataFrame(), "batting_df": pd.DataFrame()}
    test_games = pd.DataFrame(
        {
            "game_id": [201, 202],
            "season": [2023, 2023],
            "game_date": [date(2023, 4, 6), date(2023, 4, 11)],
            "home_team": ["NYY", "LAD"],
            "away_team": ["BOS", "SFG"],
            "home_score": [5, 2],
            "away_score": [3, 4],
        }
    )
    captured: list[tuple] = []

    class _FakeModel:
        def predict_full(self, raw_id, meta, **ctx):  # noqa: ANN001, ANN003
            captured.append((meta, ctx))
            return {"probability": 0.55}

    preds = MLBBacktester(_FakeDB({}))._predict_games(_FakeModel(), test_games, supporting, 2023)

    assert [p.predicted_win_prob for p in preds] == [0.55, 0.55]
    assert preds[0].home_won is True  # 5 > 3
    assert preds[1].home_won is False  # 2 < 4
    assert len(captured[0][1]["games_df"]) == 2
    assert len(captured[1][1]["games_df"]) == 3
    # MLB uses the "win" contract type (not moneyline).
    assert captured[0][0].contract_type == "win"
    assert captured[0][0].domain == "mlb"
    assert captured[0][0].extra["is_home"] is True


def test_run_full_with_mocked_trainer_and_model() -> None:
    seasons = pd.DataFrame({"season": [2021, 2022, 2023]})
    games_2023 = pd.DataFrame(
        {
            "game_id": [1, 2],
            "season": [2023, 2023],
            "game_date": [pd.Timestamp("2023-04-10"), pd.Timestamp("2023-04-12")],
            "home_team": ["A", "B"],
            "away_team": ["C", "D"],
            "home_score": [5, 0],
            "away_score": [2, 1],
        }
    )
    support_games = pd.DataFrame(
        {
            "game_date": [pd.Timestamp("2023-04-01")],
            "home_team": ["A"],
            "away_team": ["C"],
            "home_score": [3],
            "away_score": [2],
        }
    )

    def fetch(query, params=None):  # noqa: ANN001
        if "DISTINCT season" in query:
            return seasons
        if "WHERE season = %s" in query:
            return games_2023
        if "WHERE season >= %s" in query:
            return support_games
        return pd.DataFrame()

    db = MagicMock()
    db.fetch_dataframe.side_effect = fetch

    fake_model = MagicMock()
    fake_model._loaded = True
    fake_model.predict_full.return_value = {"probability": 0.65}

    with (
        patch("sibyl.domains.mlb.trainer.MLBModelTrainer") as mock_trainer,
        patch("sibyl.domains.mlb.model.MLBPredictionModel", return_value=fake_model),
    ):
        mock_trainer.return_value.train.return_value = {}
        report = MLBBacktester(db, model_dir="/tmp/mlb_bt_test").run(
            train_start=2021, min_train_seasons=2
        )

    # available=[2021,2022,2023]; first_test=2023; train=[2021,2022] (>=2) → 2023 tested
    assert len(report.season_reports) == 1
    sr = report.season_reports[0]
    assert sr.season == 2023
    assert sr.n_games == 2
    # both home wins (5>2, 0<1 → game2 home lost); prob 0.65 predicts home → 1 right, 1 wrong
    assert sr.win_accuracy == 0.5


def test_run_raises_timeout_when_wall_clock_budget_exceeded(monkeypatch) -> None:
    """A per-fold retraining sweep that outruns ``max_runtime_seconds`` raises
    TimeoutError *between* folds (OPS #2306) — so ``autopilot retrain`` records a
    ``backtest_timeout`` decision instead of the service SIGTERM-ing mid-sweep.
    The first fold completes; the second fold's pre-check trips the budget."""
    seasons = pd.DataFrame({"season": [2021, 2022, 2023, 2024]})
    games = pd.DataFrame(
        {
            "game_id": [1],
            "season": [2023],
            "game_date": [pd.Timestamp("2023-04-10")],
            "home_team": ["A"],
            "away_team": ["C"],
            "home_score": [5],
            "away_score": [2],
        }
    )

    def fetch(query, params=None):  # noqa: ANN001
        if "DISTINCT season" in query:
            return seasons
        if "WHERE season = %s" in query:
            return games
        return pd.DataFrame()

    db = MagicMock()
    db.fetch_dataframe.side_effect = fetch

    fake_model = MagicMock()
    fake_model._loaded = True
    fake_model.predict_full.return_value = {"probability": 0.65}

    # Monotonic ticks consumed by WalkForwardDeadline: construction (start=0),
    # fold-0 pre-check (0 → within budget, fold runs), fold-1 pre-check (10_000
    # → over the 1800s budget → raise). Held at 10_000 thereafter.
    ticks = iter([0.0, 0.0, 10_000.0])
    monkeypatch.setattr(
        "sibyl.backtesting.winprob.time.monotonic",
        lambda: next(ticks, 10_000.0),
    )

    with (
        patch("sibyl.domains.mlb.trainer.MLBModelTrainer") as mock_trainer,
        patch("sibyl.domains.mlb.model.MLBPredictionModel", return_value=fake_model),
    ):
        mock_trainer.return_value.train.return_value = {}
        with pytest.raises(TimeoutError, match="mlb walk-forward backtest exceeded"):
            MLBBacktester(db, model_dir="/tmp/mlb_bt_timeout").run(
                train_start=2021, min_train_seasons=2, max_runtime_seconds=1800
            )
