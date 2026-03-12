"""Tests for NHL GoaltendingFeatureExtractor."""

from __future__ import annotations

import math

import pandas as pd
import pytest

from sibyl.domains.nhl.features.goaltending import (
    _LEAGUE_AVG_SV_PCT,
    GoaltendingFeatureExtractor,
)


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "home_starter_id": 100,
        "away_starter_id": 200,
    }


@pytest.fixture()
def goalie_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [100, 101, 200, 201],
            "team": ["BOS", "BOS", "TOR", "TOR"],
            "season": [2025, 2025, 2025, 2025],
            "games_played": [45, 20, 50, 15],
            "games_started": [42, 18, 48, 12],
            "wins": [25, 10, 28, 6],
            "losses": [12, 6, 15, 5],
            "ot_losses": [5, 2, 5, 1],
            "save_pct": [0.920, 0.905, 0.915, 0.900],
            "gaa": [2.40, 2.90, 2.60, 3.10],
            "shutouts": [4, 1, 3, 0],
            "saves": [1200, 500, 1300, 400],
            "shots_against": [1304, 553, 1421, 444],
            "goals_against": [104, 53, 121, 44],
            "toi": [2700.0, 1080.0, 3000.0, 900.0],
        }
    )


class TestGoaltendingFeatureExtractor:
    def test_feature_names_complete(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        expected = {
            "home_starter_sv_pct",
            "home_starter_gaa",
            "home_starter_gsaa",
            "home_starter_shutouts",
            "home_starter_games_started",
            "away_starter_sv_pct",
            "away_starter_gaa",
            "away_starter_gsaa",
            "away_starter_shutouts",
            "away_starter_games_started",
            "starter_sv_pct_diff",
            "starter_gaa_diff",
            "starter_gsaa_diff",
            "home_backup_gaa",
            "away_backup_gaa",
            "home_starter_sv_pct_6g",
            "away_starter_sv_pct_6g",
            "home_starter_gaa_6g",
            "away_starter_gaa_6g",
            "home_starter_trend",
            "away_starter_trend",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = GoaltendingFeatureExtractor()
        assert len(ext._feature_names()) == 21

    def test_home_starter_sv_pct(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)

    def test_away_starter_sv_pct(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["away_starter_sv_pct"] == pytest.approx(0.915)

    def test_home_starter_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_away_starter_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["away_starter_gaa"] == pytest.approx(2.60)

    def test_home_starter_shutouts(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_shutouts"] == pytest.approx(4.0)

    def test_home_starter_games_started(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert features["home_starter_games_started"] == pytest.approx(42.0)

    def test_gsaa_calculation(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # GSAA = saves - (shots_against * league_avg)
        expected_home = 1200 - (1304 * _LEAGUE_AVG_SV_PCT)
        expected_away = 1300 - (1421 * _LEAGUE_AVG_SV_PCT)
        assert features["home_starter_gsaa"] == pytest.approx(expected_home, rel=1e-4)
        assert features["away_starter_gsaa"] == pytest.approx(expected_away, rel=1e-4)

    def test_sv_pct_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        expected = 0.920 - 0.915
        assert features["starter_sv_pct_diff"] == pytest.approx(expected, rel=1e-4)

    def test_gaa_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # gaa_diff = away_gaa - home_gaa (positive = home better)
        expected = 2.60 - 2.40
        assert features["starter_gaa_diff"] == pytest.approx(expected, rel=1e-4)

    def test_gsaa_diff(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        home_gsaa = 1200 - (1304 * _LEAGUE_AVG_SV_PCT)
        away_gsaa = 1300 - (1421 * _LEAGUE_AVG_SV_PCT)
        expected = home_gsaa - away_gsaa
        assert features["starter_gsaa_diff"] == pytest.approx(expected, rel=1e-4)

    def test_backup_gaa(self, sample_game, goalie_df):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        # BOS backup is player 101 (gaa=2.90), TOR backup is player 201 (gaa=3.10)
        assert features["home_backup_gaa"] == pytest.approx(2.90)
        assert features["away_backup_gaa"] == pytest.approx(3.10)

    def test_fallback_to_most_started_goalie(self, goalie_df):
        """When no starter ID given, uses goalie with most games started."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Player 100 has 42 GS (most for BOS), should be selected
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_backup_when_no_starter_id(self, goalie_df):
        """Without starter ID, backup is the second-most-started goalie."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Fallback starter = 100, so backup = 101 (gaa=2.90)
        assert features["home_backup_gaa"] == pytest.approx(2.90)

    def test_none_goalie_df_returns_nan(self, sample_game):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, None)
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_empty_goalie_df_returns_nan(self, sample_game):
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        for val in features.values():
            assert val is None or math.isnan(val)

    def test_missing_starter_in_df(self, goalie_df):
        """Starter not found in goalie_df falls back to team's most-started."""
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "home_starter_id": 99999,  # not in df
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df)
        # Falls back to most-started BOS goalie (100)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["away_starter_sv_pct"] == pytest.approx(0.915)

    def test_season_filtering(self, sample_game):
        """Only goalies from the matching season are used."""
        df = pd.DataFrame(
            {
                "player_id": [100, 100],
                "team": ["BOS", "BOS"],
                "season": [2025, 2024],
                "games_played": [45, 50],
                "games_started": [42, 48],
                "wins": [25, 30],
                "losses": [12, 10],
                "ot_losses": [5, 4],
                "save_pct": [0.920, 0.900],
                "gaa": [2.40, 3.00],
                "shutouts": [4, 2],
                "saves": [1200, 1100],
                "shots_against": [1304, 1222],
                "goals_against": [104, 122],
                "toi": [2700.0, 2800.0],
            }
        )
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_single_team_goalie_no_backup(self):
        """Team with only one goalie -> backup GAA is NaN."""
        df = pd.DataFrame(
            {
                "player_id": [100, 200],
                "team": ["BOS", "TOR"],
                "season": [2025, 2025],
                "games_played": [50, 50],
                "games_started": [50, 50],
                "wins": [30, 28],
                "losses": [15, 17],
                "ot_losses": [5, 5],
                "save_pct": [0.920, 0.915],
                "gaa": [2.40, 2.60],
                "shutouts": [5, 3],
                "saves": [1300, 1400],
                "shots_against": [1413, 1530],
                "goals_against": [113, 130],
                "toi": [3000.0, 3000.0],
            }
        )
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, df)
        assert math.isnan(features["home_backup_gaa"])
        assert math.isnan(features["away_backup_gaa"])

    def test_missing_save_pct_column(self, sample_game):
        """Goalie row without save_pct returns NaN for that stat."""
        df = pd.DataFrame(
            {
                "player_id": [100, 200],
                "team": ["BOS", "TOR"],
                "season": [2025, 2025],
                "games_played": [50, 50],
                "games_started": [50, 50],
                "gaa": [2.40, 2.60],
                "shutouts": [5, 3],
                "saves": [1300, 1400],
                "shots_against": [1413, 1530],
                "goals_against": [113, 130],
            }
        )
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert math.isnan(features["home_starter_sv_pct"])
        assert math.isnan(features["away_starter_sv_pct"])
        # GAA should still work
        assert features["home_starter_gaa"] == pytest.approx(2.40)

    def test_missing_saves_column_gsaa_nan(self, sample_game):
        """Without saves column, GSAA is NaN."""
        df = pd.DataFrame(
            {
                "player_id": [100, 200],
                "team": ["BOS", "TOR"],
                "season": [2025, 2025],
                "games_played": [50, 50],
                "games_started": [50, 50],
                "save_pct": [0.920, 0.915],
                "gaa": [2.40, 2.60],
                "shutouts": [5, 3],
                "shots_against": [1413, 1530],
            }
        )
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert math.isnan(features["home_starter_gsaa"])
        assert math.isnan(features["away_starter_gsaa"])

    def test_rolling_features_nan_without_games_df(self, sample_game, goalie_df):
        """Rolling features are NaN when using goalie_df path (no game log)."""
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(sample_game, goalie_df)
        assert math.isnan(features["home_starter_sv_pct_6g"])
        assert math.isnan(features["away_starter_sv_pct_6g"])
        assert math.isnan(features["home_starter_gaa_6g"])
        assert math.isnan(features["away_starter_gaa_6g"])
        assert math.isnan(features["home_starter_trend"])
        assert math.isnan(features["away_starter_trend"])


class TestPointInTimePath:
    """Tests for the games_df-based point-in-time goalie stats path."""

    @pytest.fixture()
    def games_df(self) -> pd.DataFrame:
        """8 games: goalie 100 starts 5 home for BOS, goalie 200 starts 5 away for TOR."""
        from datetime import date

        return pd.DataFrame(
            {
                "game_id": list(range(1, 9)),
                "season": [2025] * 8,
                "game_date": [
                    date(2025, 10, 10),
                    date(2025, 10, 12),
                    date(2025, 10, 14),
                    date(2025, 10, 16),
                    date(2025, 10, 18),
                    date(2025, 10, 20),
                    date(2025, 10, 22),
                    date(2025, 10, 24),
                ],
                "home_team": ["BOS", "TOR", "BOS", "TOR", "BOS", "TOR", "BOS", "TOR"],
                "away_team": ["TOR", "BOS", "TOR", "BOS", "TOR", "BOS", "TOR", "BOS"],
                "home_score": [3, 2, 2, 4, 1, 3, 2, 1],
                "away_score": [2, 3, 1, 2, 3, 2, 0, 4],
                "home_shots": [30, 28, 32, 35, 25, 30, 28, 26],
                "away_shots": [27, 30, 26, 28, 31, 25, 30, 32],
                "home_starter_id": [100, 200, 100, 200, 100, 200, 100, 200],
                "away_starter_id": [200, 100, 200, 100, 200, 100, 200, 100],
                "game_state": ["OFF"] * 8,
            }
        )

    def test_pit_path_sv_pct(self, games_df):
        """Point-in-time SV% computed from game-level shots/goals."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # Goalie 100 (BOS): home starts (games 1,3,5,7), away starts (games 2,4,6,8)
        # Home starts: SA = away_shots = [27,26,31,30] = 114, GA = away_score = [2,1,3,0] = 6
        # Away starts: SA = home_shots = [28,35,30,26] = 119, GA = home_score = [2,4,3,1] = 10
        # Total: SA=233, GA=16, Saves=217, SV% = 217/233 ≈ 0.9313
        expected_sv = 217.0 / 233.0
        assert features["home_starter_sv_pct"] == pytest.approx(expected_sv, rel=1e-3)
        assert not math.isnan(features["home_starter_sv_pct"])

    def test_pit_path_gaa(self, games_df):
        """Point-in-time GAA = goals_against / games_started."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # Goalie 100: 16 GA in 8 games = 2.0 GAA
        assert features["home_starter_gaa"] == pytest.approx(2.0, rel=1e-3)

    def test_pit_path_gsaa(self, games_df):
        """Point-in-time GSAA = saves - (SA * league_avg_sv_pct)."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # Goalie 100: saves=217, SA=233, GSAA = 217 - (233 * 0.906) = 5.902
        expected = 217.0 - (233.0 * _LEAGUE_AVG_SV_PCT)
        assert features["home_starter_gsaa"] == pytest.approx(expected, rel=1e-3)

    def test_pit_path_games_started(self, games_df):
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)
        assert features["home_starter_games_started"] == pytest.approx(8.0)

    def test_pit_path_shutouts(self, games_df):
        """Goalie 100 has one shutout (game 7: away_score=0)."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)
        assert features["home_starter_shutouts"] == pytest.approx(1.0)

    def test_pit_path_excludes_future_games(self, games_df):
        """Only games before game_date are used (no leakage)."""
        from datetime import date

        # Set game_date to after only 4 games
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 17),  # after games 1-4 only
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # Goalie 100 has 4 starts before 10/17
        assert features["home_starter_games_started"] == pytest.approx(4.0)

    def test_pit_path_fallback_no_game_date(
        self,
        games_df,
    ):
        """Without game_date, falls back to goalie_df."""
        goalie_df = pd.DataFrame(
            {
                "player_id": [100, 200],
                "team": ["BOS", "TOR"],
                "season": [2025, 2025],
                "games_played": [50, 50],
                "games_started": [50, 50],
                "save_pct": [0.920, 0.915],
                "gaa": [2.40, 2.60],
                "shutouts": [5, 3],
                "saves": [1300, 1400],
                "shots_against": [1413, 1530],
                "goals_against": [113, 130],
            }
        )
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "home_starter_id": 100,
            "away_starter_id": 200,
            # no game_date
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, goalie_df, games_df=games_df)
        # Should use goalie_df values (season-cumulative)
        assert features["home_starter_sv_pct"] == pytest.approx(0.920)

    def test_pit_path_no_starter_id_resolves_most_frequent(self, games_df):
        """Without starter ID, resolves to most frequent starter from game log."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 26),
            # no starter IDs
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)
        # Goalie 100 is the only BOS starter in the data → should be resolved
        assert not math.isnan(features["home_starter_sv_pct"])
        assert features["home_starter_games_started"] == pytest.approx(8.0)


class TestRollingFeatures:
    """Tests for 6-game rolling goalie performance features."""

    @pytest.fixture()
    def games_df_10(self) -> pd.DataFrame:
        """10 games with goalie 100 starting all for BOS (varying performance)."""
        from datetime import date, timedelta

        base = date(2025, 10, 10)
        n = 10
        return pd.DataFrame(
            {
                "game_id": list(range(1, n + 1)),
                "season": [2025] * n,
                "game_date": [base + timedelta(days=2 * i) for i in range(n)],
                "home_team": ["BOS"] * n,
                "away_team": ["TOR"] * n,
                # Goals against: first 5 games bad (3/game), last 5 good (1/game)
                "home_score": [3] * n,
                "away_score": [3, 3, 3, 3, 3, 1, 1, 1, 1, 1],
                "home_shots": [30] * n,
                "away_shots": [30] * n,
                "home_starter_id": [100] * n,
                "away_starter_id": [200] * n,
                "game_state": ["OFF"] * n,
            }
        )

    def test_rolling_sv_pct(self, games_df_10):
        """6-game rolling SV% uses last 6 games only."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 30),  # after all 10 games
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df_10)

        # Last 6 games (5-10): GA = [3,1,1,1,1,1] = 8, SA = 6*30 = 180
        # Saves = 180 - 8 = 172, SV% = 172/180 = 0.9556
        expected = 172.0 / 180.0
        assert features["home_starter_sv_pct_6g"] == pytest.approx(expected, rel=1e-3)

    def test_rolling_gaa(self, games_df_10):
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 30),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df_10)

        # Last 6 games: GA = 8, games = 6, GAA = 8/6 = 1.333
        assert features["home_starter_gaa_6g"] == pytest.approx(8.0 / 6.0, rel=1e-3)

    def test_rolling_trend_positive(self, games_df_10):
        """Goalie improving: last 3 games better than prior 3."""
        from datetime import date

        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 30),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df_10)

        # Last 6 games: GA = [3,1,1,1,1,1], split at mid (3+3)
        # Older 3 (games 5,6,7): GA=[3,1,1]=5, SA=90, SV%=85/90=0.944
        # Newer 3 (games 8,9,10): GA=[1,1,1]=3, SA=90, SV%=87/90=0.967
        # Trend = 0.967 - 0.944 = +0.022 (positive = improving)
        assert features["home_starter_trend"] > 0

    def test_rolling_nan_with_few_games(self):
        """Rolling features are NaN when goalie has < 3 starts."""
        from datetime import date

        games_df = pd.DataFrame(
            {
                "game_id": [1, 2],
                "season": [2025, 2025],
                "game_date": [date(2025, 10, 10), date(2025, 10, 12)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [3, 2],
                "away_score": [2, 1],
                "home_shots": [30, 28],
                "away_shots": [27, 25],
                "home_starter_id": [100, 100],
                "away_starter_id": [200, 200],
                "game_state": ["OFF", "OFF"],
            }
        )
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 14),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # 2 games < _MIN_GAMES_FOR_STATS (3) → rolling features NaN
        assert math.isnan(features["home_starter_sv_pct_6g"])
        assert math.isnan(features["home_starter_gaa_6g"])

    def test_season_to_date_still_computed_with_few_games(self):
        """Base features still computed even when rolling is NaN."""
        from datetime import date

        games_df = pd.DataFrame(
            {
                "game_id": [1, 2],
                "season": [2025, 2025],
                "game_date": [date(2025, 10, 10), date(2025, 10, 12)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [3, 2],
                "away_score": [2, 1],
                "home_shots": [30, 28],
                "away_shots": [27, 25],
                "home_starter_id": [100, 100],
                "away_starter_id": [200, 200],
                "game_state": ["OFF", "OFF"],
            }
        )
        game = {
            "home_team": "BOS",
            "away_team": "TOR",
            "season": 2025,
            "game_date": date(2025, 10, 14),
            "home_starter_id": 100,
            "away_starter_id": 200,
        }
        ext = GoaltendingFeatureExtractor()
        features = ext.extract(game, None, games_df=games_df)

        # 2 games: SA=27+25=52 (away_shots when BOS at home), GA=2+1=3
        # SV% = 49/52 ≈ 0.9423
        assert not math.isnan(features["home_starter_sv_pct"])
        assert features["home_starter_games_started"] == pytest.approx(2.0)
