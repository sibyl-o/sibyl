"""Unit tests for EdgeFeatureExtractor.

The extractor is tested with hand-built DataFrames matching the schema
of ``nhl_edge_puck_tracking`` and ``nhl_edge_skater_season``. No DB
access; deterministic fixtures.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.edge_features import EdgeFeatureExtractor


@pytest.fixture
def extractor() -> EdgeFeatureExtractor:
    return EdgeFeatureExtractor()


@pytest.fixture
def game() -> dict:
    return {
        "home_team": "EDM",
        "away_team": "VGK",
        "season": 2026,
        "game_date": date(2026, 4, 30),
    }


@pytest.fixture
def puck_df() -> pd.DataFrame:
    """Five past games per team, deterministic values."""
    rows = []
    base_date = date(2026, 4, 1)
    # EDM home: 5 games, scoring profile = high pressure
    for i in range(5):
        rows.append(
            {
                "game_id": 2025020100 + i,
                "team": "EDM",
                "game_date": pd.Timestamp(base_date) + pd.Timedelta(days=i * 2),
                "shots_on_goal": 30 + i,
                "high_danger_shots": 9 + i,
                "midrange_shots": 12,
                "long_range_shots": 9,
                "avg_shot_distance_ft": 28.0 + i * 0.5,
                "avg_shot_speed_mph": 70.0 + i,
                "off_zone_time_pct": 0.55 + i * 0.005,
                "def_zone_time_pct": 0.20,
                "pre_shot_movement_pct": 0.40,
                "rush_shot_pct": 0.30,
            }
        )
    # VGK low pressure
    for i in range(5):
        rows.append(
            {
                "game_id": 2025020200 + i,
                "team": "VGK",
                "game_date": pd.Timestamp(base_date) + pd.Timedelta(days=i * 2),
                "shots_on_goal": 25,
                "high_danger_shots": 5,
                "midrange_shots": 12,
                "long_range_shots": 8,
                "avg_shot_distance_ft": 33.0,
                "avg_shot_speed_mph": 65.0,
                "off_zone_time_pct": 0.45,
                "def_zone_time_pct": 0.25,
                "pre_shot_movement_pct": 0.30,
                "rush_shot_pct": 0.20,
            }
        )
    return pd.DataFrame(rows)


@pytest.fixture
def skater_season_df() -> pd.DataFrame:
    """Season aggregates for both teams."""
    rows = []
    # EDM: 3 fast skaters
    for pid in (1, 2, 3):
        rows.append(
            {
                "season": 2026,
                "player_id": pid,
                "team": "EDM",
                "games_played": 80,
                "top_skating_speed": 23.5,
                "top_shot_speed": 100.0,
                "skating_distance_miles": 200.0,
                "high_danger_shot_pct": 0.30,
            }
        )
    # VGK: 3 slower skaters
    for pid in (4, 5, 6):
        rows.append(
            {
                "season": 2026,
                "player_id": pid,
                "team": "VGK",
                "games_played": 80,
                "top_skating_speed": 22.0,
                "top_shot_speed": 95.0,
                "skating_distance_miles": 180.0,
                "high_danger_shot_pct": 0.22,
            }
        )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Feature surface
# ---------------------------------------------------------------------------


class TestFeatureNames:
    def test_at_least_40_features(self, extractor: EdgeFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert len(names) >= 40

    def test_no_duplicates(self, extractor: EdgeFeatureExtractor) -> None:
        names = extractor.feature_names()
        assert len(names) == len(set(names))

    def test_includes_home_and_away_puck_features(
        self,
        extractor: EdgeFeatureExtractor,
    ) -> None:
        names = set(extractor.feature_names())
        for side in ("home", "away"):
            for key in (
                "avg_shot_distance_ft",
                "high_danger_shot_rate",
                "off_zone_time_pct",
                "shots_per_game",
                "pre_shot_movement_pct",
                "rush_shot_pct",
            ):
                assert f"{side}_{key}" in names

    def test_includes_diffs(self, extractor: EdgeFeatureExtractor) -> None:
        names = set(extractor.feature_names())
        for diff in (
            "shot_distance_diff",
            "high_danger_rate_diff",
            "off_zone_time_diff",
            "top_skating_speed_diff",
        ):
            assert diff in names

    def test_includes_composites(self, extractor: EdgeFeatureExtractor) -> None:
        names = set(extractor.feature_names())
        for n in (
            "home_offensive_pressure_score",
            "away_offensive_pressure_score",
            "offensive_pressure_diff",
            "home_chaos_score",
            "chaos_diff",
        ):
            assert n in names


# ---------------------------------------------------------------------------
# Empty / missing-input behavior
# ---------------------------------------------------------------------------


class TestEmptyInputs:
    def test_no_dfs_returns_all_nan(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
    ) -> None:
        features = extractor.extract(game)
        assert set(features.keys()) == set(extractor.feature_names())
        for v in features.values():
            assert v is None or pd.isna(v)

    def test_missing_teams_returns_all_nan(
        self,
        extractor: EdgeFeatureExtractor,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract({"season": 2026}, edge_puck_df=puck_df)
        assert all(v is None or pd.isna(v) for v in features.values())

    def test_returns_full_feature_set(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
        skater_season_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(
            game,
            edge_puck_df=puck_df,
            edge_skater_season_df=skater_season_df,
        )
        assert set(features.keys()) == set(extractor.feature_names())


# ---------------------------------------------------------------------------
# Per-team rolling puck aggregates
# ---------------------------------------------------------------------------


class TestRollingPuck:
    def test_home_avg_shot_distance_matches_mean(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # EDM distances 28.0 .. 30.0 step 0.5 -> mean = 29.0
        assert features["home_avg_shot_distance_ft"] == pytest.approx(29.0)

    def test_high_danger_rate_is_per_game_mean(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # EDM rates: 9/30, 10/31, 11/32, 12/33, 13/34
        rates = [9 / 30, 10 / 31, 11 / 32, 12 / 33, 13 / 34]
        assert features["home_high_danger_shot_rate"] == pytest.approx(
            sum(rates) / 5,
            abs=1e-4,
        )

    def test_excludes_games_after_target_date(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
    ) -> None:
        # All games AFTER game_date — should yield NaN.
        future_rows = [
            {
                "game_id": 2025021000,
                "team": "EDM",
                "game_date": pd.Timestamp(date(2026, 5, 5)),
                "shots_on_goal": 30,
                "high_danger_shots": 10,
                "midrange_shots": 12,
                "long_range_shots": 8,
                "avg_shot_distance_ft": 29.0,
                "avg_shot_speed_mph": 70.0,
                "off_zone_time_pct": 0.55,
                "def_zone_time_pct": 0.20,
                "pre_shot_movement_pct": 0.40,
                "rush_shot_pct": 0.30,
            }
        ]
        df = pd.DataFrame(future_rows)
        features = extractor.extract(game, edge_puck_df=df)
        assert pd.isna(features["home_avg_shot_distance_ft"])

    def test_uses_only_last_n_games(self, game: dict) -> None:
        extractor = EdgeFeatureExtractor(roll_games=2)
        rows = []
        # 5 historical games for EDM, ascending date — only last 2 should count
        for i in range(5):
            rows.append(
                {
                    "game_id": 2025020100 + i,
                    "team": "EDM",
                    "game_date": pd.Timestamp(date(2026, 4, 10 + i)),
                    "shots_on_goal": 30,
                    "high_danger_shots": 10,
                    "midrange_shots": 12,
                    "long_range_shots": 8,
                    "avg_shot_distance_ft": float(i),  # 0,1,2,3,4
                    "avg_shot_speed_mph": 70.0,
                    "off_zone_time_pct": 0.50,
                    "def_zone_time_pct": 0.25,
                    "pre_shot_movement_pct": 0.40,
                    "rush_shot_pct": 0.30,
                }
            )
        df = pd.DataFrame(rows)
        features = extractor.extract(game, edge_puck_df=df)
        # Last 2 distances: 4.0, 3.0 -> mean 3.5
        assert features["home_avg_shot_distance_ft"] == pytest.approx(3.5)


# ---------------------------------------------------------------------------
# Skater season aggregates
# ---------------------------------------------------------------------------


class TestSkaterSeason:
    def test_home_top_skating_speed(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        skater_season_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(
            game,
            edge_skater_season_df=skater_season_df,
        )
        assert features["home_edge_top_skating_speed"] == pytest.approx(23.5)
        assert features["away_edge_top_skating_speed"] == pytest.approx(22.0)

    def test_skating_distance_per_game(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        skater_season_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(
            game,
            edge_skater_season_df=skater_season_df,
        )
        # EDM: 200 miles / 80 GP = 2.5
        assert features["home_edge_skating_distance_pg"] == pytest.approx(2.5)
        # VGK: 180 / 80 = 2.25
        assert features["away_edge_skating_distance_pg"] == pytest.approx(2.25)

    def test_filters_by_season(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
    ) -> None:
        df = pd.DataFrame(
            [
                {
                    "season": 2025,  # wrong season
                    "player_id": 1,
                    "team": "EDM",
                    "games_played": 82,
                    "top_skating_speed": 24.0,
                    "top_shot_speed": 105.0,
                    "skating_distance_miles": 220.0,
                    "high_danger_shot_pct": 0.40,
                },
            ]
        )
        features = extractor.extract(game, edge_skater_season_df=df)
        assert pd.isna(features["home_edge_top_skating_speed"])


# ---------------------------------------------------------------------------
# Diffs + composites
# ---------------------------------------------------------------------------


class TestDiffs:
    def test_shot_distance_diff(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # home 29.0 - away 33.0 = -4.0
        assert features["shot_distance_diff"] == pytest.approx(-4.0)

    def test_top_skating_speed_diff(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        skater_season_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(
            game,
            edge_skater_season_df=skater_season_df,
        )
        # 23.5 - 22.0 = 1.5
        assert features["top_skating_speed_diff"] == pytest.approx(1.5)

    def test_diff_nan_when_either_side_missing(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
    ) -> None:
        # Only home team in puck df
        df = pd.DataFrame(
            [
                {
                    "game_id": 1,
                    "team": "EDM",
                    "game_date": pd.Timestamp(date(2026, 4, 1)),
                    "shots_on_goal": 30,
                    "high_danger_shots": 10,
                    "midrange_shots": 12,
                    "long_range_shots": 8,
                    "avg_shot_distance_ft": 28.0,
                    "avg_shot_speed_mph": 70.0,
                    "off_zone_time_pct": 0.55,
                    "def_zone_time_pct": 0.20,
                    "pre_shot_movement_pct": 0.40,
                    "rush_shot_pct": 0.30,
                }
            ]
        )
        features = extractor.extract(game, edge_puck_df=df)
        assert pd.isna(features["shot_distance_diff"])


class TestComposites:
    def test_offensive_pressure_score(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # EDM: off_zone ~0.56 * shots ~32 * hd_rate ~0.34 ≈ 6.1
        ozp = features["home_off_zone_time_pct"]
        spg = features["home_shots_per_game"]
        hdr = features["home_high_danger_shot_rate"]
        assert features["home_offensive_pressure_score"] == pytest.approx(ozp * spg * hdr)

    def test_chaos_score(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # home pre_shot 0.40 + rush 0.30 = 0.70
        assert features["home_chaos_score"] == pytest.approx(0.70)
        assert features["away_chaos_score"] == pytest.approx(0.50)
        assert features["chaos_diff"] == pytest.approx(0.20)

    def test_pressure_diff_sign(
        self,
        extractor: EdgeFeatureExtractor,
        game: dict,
        puck_df: pd.DataFrame,
    ) -> None:
        features = extractor.extract(game, edge_puck_df=puck_df)
        # EDM has higher pressure than VGK in fixture
        assert features["offensive_pressure_diff"] > 0
