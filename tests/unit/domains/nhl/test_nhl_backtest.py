"""Tests for sibyl.domains.nhl.backtest.NHLBacktester (F11.nhl).

Exercises the DB-agnostic logic (season discovery, test-game fetch, the
predict loop's leakage-safe slicing + metadata) plus a fully-mocked run()
that never touches PostgreSQL or trains a model.
"""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd

from sibyl.domains.nhl.backtest import NHLBacktester


class _FakeDB:
    """Returns canned DataFrames keyed by a distinctive SQL substring."""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self._frames = frames

    def fetch_dataframe(self, query: str, params=None) -> pd.DataFrame:  # noqa: ANN001
        for key, df in self._frames.items():
            if key in query:
                return df
        return pd.DataFrame()


def test_available_seasons() -> None:
    db = _FakeDB({"DISTINCT season": pd.DataFrame({"season": [2023, 2024, 2025]})})
    assert NHLBacktester(db)._available_seasons() == [2023, 2024, 2025]


def test_available_seasons_empty() -> None:
    assert NHLBacktester(_FakeDB({}))._available_seasons() == []


def test_fetch_test_games_converts_dates() -> None:
    games = pd.DataFrame(
        {
            "game_id": [1],
            "season": [2025],
            "game_date": [pd.Timestamp("2025-01-02")],
            "home_team": ["TOR"],
            "away_team": ["MTL"],
            "home_score": [4],
            "away_score": [2],
        }
    )
    db = _FakeDB(
        {"game_id, season, game_date, home_team, away_team, home_score, away_score": games}
    )
    out = NHLBacktester(db)._fetch_test_games(2025)
    assert len(out) == 1
    assert out.iloc[0]["game_date"] == date(2025, 1, 2)


def test_predict_games_slices_and_maps() -> None:
    support = pd.DataFrame(
        {
            "game_date": [date(2025, 1, 1), date(2025, 1, 5), date(2025, 1, 10)],
            "home_team": ["A", "B", "C"],
            "away_team": ["D", "E", "F"],
        }
    )
    supporting = {"games_df": support, "goalie_df": pd.DataFrame(), "skater_df": pd.DataFrame()}
    test_games = pd.DataFrame(
        {
            "game_id": [101, 102],
            "season": [2025, 2025],
            "game_date": [date(2025, 1, 6), date(2025, 1, 11)],
            "home_team": ["X", "Y"],
            "away_team": ["P", "Q"],
            "home_score": [3, 1],
            "away_score": [1, 2],
        }
    )
    captured: list[tuple] = []

    class _FakeModel:
        def predict_full(self, raw_id, meta, **ctx):  # noqa: ANN001, ANN003
            captured.append((meta, ctx))
            return {"probability": 0.6}

    preds = NHLBacktester(_FakeDB({}))._predict_games(_FakeModel(), test_games, supporting, 2025)

    assert [p.predicted_win_prob for p in preds] == [0.6, 0.6]
    assert preds[0].home_won is True  # 3 > 1
    assert preds[1].home_won is False  # 1 < 2
    # Leakage-safe slice: game on 1/6 sees the 2 prior support games; game on 1/11 sees all 3.
    assert len(captured[0][1]["games_df"]) == 2
    assert len(captured[1][1]["games_df"]) == 3
    # Moneyline home contract.
    assert captured[0][0].contract_type == "moneyline"
    assert captured[0][0].domain == "nhl"
    assert captured[0][0].extra["is_home"] is True


def test_predict_games_missing_probability_defaults_half() -> None:
    test_games = pd.DataFrame(
        {
            "game_id": [1],
            "season": [2025],
            "game_date": [date(2025, 1, 6)],
            "home_team": ["X"],
            "away_team": ["P"],
            "home_score": [2],
            "away_score": [3],
        }
    )

    class _StubModel:
        def predict_full(self, raw_id, meta, **ctx):  # noqa: ANN001, ANN003
            return {"confidence": 0.0}  # no 'probability' key → defaults to 0.5

    preds = NHLBacktester(_FakeDB({}))._predict_games(
        _StubModel(), test_games, {"games_df": pd.DataFrame()}, 2025
    )
    assert preds[0].predicted_win_prob == 0.5


def test_run_full_with_mocked_trainer_and_model() -> None:
    seasons = pd.DataFrame({"season": [2022, 2023, 2024]})
    games_2024 = pd.DataFrame(
        {
            "game_id": [1, 2],
            "season": [2024, 2024],
            "game_date": [pd.Timestamp("2024-10-10"), pd.Timestamp("2024-10-12")],
            "home_team": ["A", "B"],
            "away_team": ["C", "D"],
            "home_score": [3, 1],
            "away_score": [1, 2],
        }
    )
    support_games = pd.DataFrame(
        {
            "game_date": [pd.Timestamp("2024-10-01")],
            "home_team": ["A"],
            "away_team": ["C"],
            "home_score": [2],
            "away_score": [1],
        }
    )

    def fetch(query, params=None):  # noqa: ANN001
        if "DISTINCT season" in query:
            return seasons
        if "WHERE season = %s" in query:
            return games_2024
        if "WHERE season >= %s" in query:
            return support_games
        return pd.DataFrame()

    db = MagicMock()
    db.fetch_dataframe.side_effect = fetch

    fake_model = MagicMock()
    fake_model._loaded = True
    fake_model.predict_full.return_value = {"probability": 0.7}

    with (
        patch("sibyl.domains.nhl.trainer.NHLModelTrainer") as mock_trainer,
        patch("sibyl.domains.nhl.model.NHLPredictionModel", return_value=fake_model),
    ):
        mock_trainer.return_value.train.return_value = {}
        report = NHLBacktester(db, model_dir="/tmp/nhl_bt_test").run(
            train_start=2022, min_train_seasons=2
        )

    # available=[2022,2023,2024]; first_test=2024; train=[2022,2023] (>=2) → 2024 tested
    assert len(report.season_reports) == 1
    sr = report.season_reports[0]
    assert sr.season == 2024
    assert sr.n_games == 2
    assert all(p.predicted_win_prob == 0.7 for p in sr.predictions)
    # prob 0.7 predicts home win for both; game1 (3>1) correct, game2 (1<2) wrong → 0.5
    assert sr.win_accuracy == 0.5
