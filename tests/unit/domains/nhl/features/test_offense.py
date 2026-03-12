"""Tests for NHL OffenseFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.offense import OffenseFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "game_date": date(2025, 3, 15),
    }


@pytest.fixture()
def games_df() -> pd.DataFrame:
    """10 games: BOS scores 3 at home and 2 away; TOR scores 2 at home and 3 away."""
    rows = []
    for i in range(5):
        # BOS home games
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "BOS",
                "away_team": "MTL",
                "home_score": 3,
                "away_score": 2,
                "home_shots": 30,
                "away_shots": 25,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        # BOS away games
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "MTL",
                "away_team": "BOS",
                "home_score": 2,
                "away_score": 2,
                "home_shots": 28,
                "away_shots": 32,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        # TOR home games
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "TOR",
                "away_team": "OTT",
                "home_score": 4,
                "away_score": 1,
                "home_shots": 35,
                "away_shots": 22,
                "game_state": "FINAL",
            }
        )
    for i in range(5):
        # TOR away games
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "OTT",
                "away_team": "TOR",
                "home_score": 3,
                "away_score": 3,
                "home_shots": 30,
                "away_shots": 30,
                "game_state": "FINAL",
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture()
def skater_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [10, 20, 30, 40],
            "team": ["BOS", "BOS", "TOR", "TOR"],
            "season": [2025, 2025, 2025, 2025],
            "goals": [25, 20, 30, 18],
            "pp_goals": [8, 5, 10, 4],
            "shots": [180, 150, 200, 140],
            "games_played": [60, 58, 62, 55],
        }
    )


class TestOffenseFeatureExtractor:
    def test_feature_names_complete(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        expected = {
            "home_gf_per_game",
            "away_gf_per_game",
            "home_pp_pct",
            "away_pp_pct",
            "home_shots_per_game",
            "away_shots_per_game",
            "home_shooting_pct",
            "away_shooting_pct",
            "home_pp_goals_per_game",
            "away_pp_goals_per_game",
            "gf_per_game_diff",
            "pp_pct_diff",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = OffenseFeatureExtractor()
        assert len(ext._feature_names()) == 12

    def test_home_gf_per_game(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS: 5 home games scoring 3 each + 5 away games scoring 2 each = 25/10 = 2.5
        assert features["home_gf_per_game"] == pytest.approx(2.5)

    def test_away_gf_per_game(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # TOR: 5 home scoring 4 + 5 away scoring 3 = 35/10 = 3.5
        assert features["away_gf_per_game"] == pytest.approx(3.5)

    def test_home_shots_per_game(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS: 5*30 (home) + 5*32 (away) = 310/10 = 31.0
        assert features["home_shots_per_game"] == pytest.approx(31.0)

    def test_away_shots_per_game(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # TOR: 5*35 (home) + 5*30 (away) = 325/10 = 32.5
        assert features["away_shots_per_game"] == pytest.approx(32.5)

    def test_shooting_pct(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS shooting% = gf_pg / shots_pg = 2.5 / 31.0
        assert features["home_shooting_pct"] == pytest.approx(2.5 / 31.0, rel=1e-4)

    def test_gf_per_game_diff(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # home - away = 2.5 - 3.5 = -1.0
        assert features["gf_per_game_diff"] == pytest.approx(-1.0)

    def test_pp_pct(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS: pp_goals = 8+5=13, max gp = 60, pp_pct = 13/(60*5.0)
        expected_home = 13.0 / (60 * 5.0)
        assert features["home_pp_pct"] == pytest.approx(expected_home, rel=1e-4)

    def test_pp_goals_per_game(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        # BOS: pp_goals=13, gp=60 -> 13/60
        assert features["home_pp_goals_per_game"] == pytest.approx(13.0 / 60.0, rel=1e-4)

    def test_pp_pct_diff(self, sample_game, games_df, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, skater_df)
        h_pp = 13.0 / (60 * 5.0)
        a_pp = 14.0 / (62 * 5.0)
        assert features["pp_pct_diff"] == pytest.approx(h_pp - a_pp, rel=1e-4)

    def test_none_games_df_returns_nan(self, sample_game, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, None, skater_df)
        assert math.isnan(features["home_gf_per_game"])
        assert math.isnan(features["home_shots_per_game"])

    def test_none_skater_df_returns_nan_for_pp(self, sample_game, games_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, games_df, None)
        assert math.isnan(features["home_pp_pct"])
        assert math.isnan(features["away_pp_pct"])
        # GF should still be computed from games_df
        assert not math.isnan(features["home_gf_per_game"])

    def test_empty_games_df(self, sample_game, skater_df):
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame(), skater_df)
        assert math.isnan(features["home_gf_per_game"])

    def test_team_not_in_games_df(self, skater_df):
        game = {
            "home_team": "NYR",
            "away_team": "NYI",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 3, 1)],
                "home_team": ["BOS"],
                "away_team": ["TOR"],
                "home_score": [3],
                "away_score": [2],
                "home_shots": [30],
                "away_shots": [25],
                "game_state": ["FINAL"],
            }
        )
        ext = OffenseFeatureExtractor()
        features = ext.extract(game, df, skater_df)
        assert math.isnan(features["home_gf_per_game"])
        assert math.isnan(features["away_gf_per_game"])

    def test_season_filtering(self, sample_game, skater_df):
        """Only games from the matching season are used."""
        df = pd.DataFrame(
            {
                "season": [2025, 2024],
                "game_date": [date(2025, 3, 1), date(2024, 3, 1)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "home_shots": [30, 50],
                "away_shots": [25, 15],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, df, skater_df)
        # Only 2025 game: BOS scored 3 in 1 game
        assert features["home_gf_per_game"] == pytest.approx(3.0)

    def test_excludes_future_games(self, sample_game, skater_df):
        """Games on or after game_date are excluded."""
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 20)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["MTL", "MTL"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "home_shots": [30, 50],
                "away_shots": [25, 15],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, df, skater_df)
        # Only the March 1 game counts, not March 20
        assert features["home_gf_per_game"] == pytest.approx(3.0)

    def test_only_completed_games(self, sample_game, skater_df):
        """Non-completed games (LIVE, PREVIEW) are excluded."""
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 5)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["MTL", "MTL"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "home_shots": [30, 50],
                "away_shots": [25, 15],
                "game_state": ["FINAL", "LIVE"],
            }
        )
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, df, skater_df)
        assert features["home_gf_per_game"] == pytest.approx(3.0)

    def test_shooting_pct_zero_shots(self, sample_game):
        """When shots are zero, shooting_pct remains NaN (no div by zero)."""
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 3, 1)],
                "home_team": ["BOS"],
                "away_team": ["TOR"],
                "home_score": [0],
                "away_score": [0],
                "home_shots": [0],
                "away_shots": [0],
                "game_state": ["FINAL"],
            }
        )
        ext = OffenseFeatureExtractor()
        features = ext.extract(sample_game, df, None)
        # 0 shots -> shooting_pct stays NaN (no div by zero crash)
        assert math.isnan(features["home_shooting_pct"])
