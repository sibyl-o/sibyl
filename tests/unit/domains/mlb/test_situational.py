"""Tests for MLB SituationalFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.mlb.features.situational import SituationalFeatureExtractor


def _make_games_df(records: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(records)


@pytest.fixture()
def simple_games_df() -> pd.DataFrame:
    """10 NYY home wins + 5 NYY away losses before 2025-07-01."""
    rows = []
    for i in range(10):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 4, i + 1),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 5,
                "away_score": 3,
                "status": "Final",
            }
        )
    for i in range(5):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 5, i + 1),
                "home_team": "BOS",
                "away_team": "NYY",
                "home_score": 6,
                "away_score": 2,
                "status": "Final",
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "game_date": date(2025, 7, 1),
        "day_night": "N",
        "doubleheader": "N",
        "game_number": 1,
        "series_game_number": 2,
    }


class TestSituationalFeatureExtractor:
    def test_home_field_always_one(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["home_field"] == 1.0

    def test_night_game(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["day_night"] == 1.0

    def test_day_game(self, sample_game):
        game = {**sample_game, "day_night": "D"}
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["day_night"] == 0.0

    def test_is_not_doubleheader(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["is_doubleheader"] == 0.0

    def test_is_doubleheader(self, sample_game):
        game = {**sample_game, "doubleheader": "Y"}
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["is_doubleheader"] == 1.0

    def test_game_number(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["game_number"] == 1.0

    def test_games_into_series(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["games_into_series"] == 2.0

    def test_is_interleague_al_vs_nl(self):
        """NYY (AL) vs LAD (NL) is interleague."""
        game = {
            "home_team": "NYY",
            "away_team": "LAD",
            "season": 2025,
            "game_date": date(2025, 6, 1),
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["is_interleague"] == 1.0

    def test_is_not_interleague_al_vs_al(self):
        """NYY (AL) vs BOS (AL) is not interleague."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 6, 1),
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["is_interleague"] == 0.0

    def test_is_september(self):
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 9, 1),
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["is_september"] == 1.0

    def test_not_september(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert features["is_september"] == 0.0

    def test_days_to_deadline_before(self):
        """July 1 → 30 days to July 31 deadline → 30/90 normalized."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 7, 1),
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["days_to_deadline"] == pytest.approx(30 / 90)

    def test_days_to_deadline_after_capped_at_zero(self):
        """August 5 → deadline passed → 0."""
        game = {
            "home_team": "NYY",
            "away_team": "BOS",
            "season": 2025,
            "game_date": date(2025, 8, 5),
        }
        ext = SituationalFeatureExtractor()
        features = ext.extract(game, games_df=None)
        assert features["days_to_deadline"] == 0.0

    def test_win_pct_season(self, simple_games_df, sample_game):
        """NYY: 10 home wins + 5 away losses = 10/15 overall win pct."""
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=simple_games_df)
        # NYY: 10 wins in 15 games = 0.667
        assert features["home_win_pct_season"] == pytest.approx(10 / 15, rel=1e-3)

    def test_home_home_win_pct(self, simple_games_df, sample_game):
        """NYY wins all 10 home games."""
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=simple_games_df)
        assert features["home_home_win_pct"] == pytest.approx(1.0)

    def test_away_away_win_pct(self, simple_games_df, sample_game):
        """NYY loses all 5 road games."""
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=simple_games_df)
        assert features["away_away_win_pct"] == pytest.approx(0.0)

    def test_games_into_season(self, simple_games_df, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=simple_games_df)
        assert features["games_into_season"] == pytest.approx(15 / 162, rel=1e-3)

    def test_games_back_from_standings(self, sample_game):
        standings = pd.DataFrame(
            {
                "season": [2025, 2025],
                "team": ["NYY", "BOS"],
                "as_of_date": [date(2025, 6, 30), date(2025, 6, 30)],
                "wins": [45, 40],
                "losses": [30, 35],
                "run_diff": [50, 20],
                "division": ["ALE", "ALE"],
                "league": ["AL", "AL"],
                "games_back": [0.0, 5.0],
            }
        )
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None, standings_df=standings)
        assert features["home_games_back"] == pytest.approx(0.0)
        assert features["away_games_back"] == pytest.approx(5.0)

    def test_no_games_df_returns_nan_for_win_pct(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        assert math.isnan(features["home_win_pct_season"])
        assert math.isnan(features["away_win_pct_season"])

    def test_feature_names_complete(self, sample_game):
        ext = SituationalFeatureExtractor()
        features = ext.extract(sample_game, games_df=None)
        expected = {
            "home_field",
            "day_night",
            "is_doubleheader",
            "game_number",
            "is_interleague",
            "games_into_series",
            "home_win_pct_season",
            "away_win_pct_season",
            "home_home_win_pct",
            "away_away_win_pct",
            "games_into_season",
            "is_september",
            "days_to_deadline",
            "home_games_back",
            "away_games_back",
        }
        assert set(features.keys()) == expected
