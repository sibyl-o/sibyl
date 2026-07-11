"""Tests for NHLFeatureExtractor orchestrator."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.extractor import NHLFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "game_date": date(2025, 3, 15),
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


@pytest.fixture()
def games_df() -> pd.DataFrame:
    rows = []
    for i in range(10):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 3, i + 1),
                "home_team": "BOS",
                "away_team": "TOR",
                "home_score": 3 + (i % 2),
                "away_score": 2,
                "home_shots": 32,
                "away_shots": 28,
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
            "plus_minus": [15, 10, 20, -5],
        }
    )


class TestNHLFeatureExtractorInit:
    def test_creates_all_sub_extractors(self):
        ext = NHLFeatureExtractor()
        assert ext._goaltending is not None
        assert ext._offense is not None
        assert ext._defense is not None
        assert ext._situational is not None
        assert ext._momentum is not None
        assert ext._matchup is not None
        assert ext._market is not None
        assert ext._edge is not None

    def test_accepts_db_param(self):
        ext = NHLFeatureExtractor(db="fake_db")
        assert ext._db == "fake_db"


class TestNHLFeatureExtractorExtract:
    def test_extract_returns_dict(self, sample_game):
        ext = NHLFeatureExtractor()
        features = ext.extract(sample_game)
        assert isinstance(features, dict)

    def test_extract_returns_all_feature_groups(self, sample_game, goalie_df, games_df, skater_df):
        ext = NHLFeatureExtractor()
        features = ext.extract(
            sample_game,
            games_df=games_df,
            goalie_df=goalie_df,
            skater_df=skater_df,
        )
        # Spot-check one feature from each group
        assert "home_starter_sv_pct" in features  # goaltending
        assert "home_gf_per_game" in features  # offense
        assert "home_ga_per_game" in features  # defense
        assert "home_ice_advantage" in features  # situational
        assert "home_win_streak" in features  # momentum
        assert "h2h_games_played" in features  # matchup
        assert "opening_line" in features  # market
        assert "home_avg_shot_distance_ft" in features  # edge

    def test_edge_features_present_with_edge_dfs(self, sample_game):
        """EDGE puck features populate when edge_puck_df is supplied."""
        ext = NHLFeatureExtractor()
        edge_puck_df = pd.DataFrame(
            [
                {
                    "game_id": 1,
                    "team": "BOS",
                    "game_date": pd.Timestamp(date(2025, 3, 1)),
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
                },
                {
                    "game_id": 1,
                    "team": "TOR",
                    "game_date": pd.Timestamp(date(2025, 3, 1)),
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
                },
            ]
        )
        features = ext.extract(sample_game, edge_puck_df=edge_puck_df)
        assert features["home_avg_shot_distance_ft"] == pytest.approx(28.0)
        assert features["away_avg_shot_distance_ft"] == pytest.approx(33.0)
        assert features["shot_distance_diff"] == pytest.approx(-5.0)

    def test_all_nan_when_no_data(self, sample_game):
        """With all DataFrames None, data-dependent features are NaN."""
        _ALWAYS_POPULATED = {
            "home_ice_advantage",
            "is_playoff_hunt",
            "same_division",
            "same_conference",
            # is_playoff_game is always emitted (0.0 for regular season,
            # 1.0 for playoffs) — never NaN. Series-specific features stay
            # NaN unless playoff state is detected.
            "is_playoff_game",
        }
        ext = NHLFeatureExtractor()
        features = ext.extract(sample_game)
        for key, val in features.items():
            if key in _ALWAYS_POPULATED:
                continue
            assert val is None or (isinstance(val, float) and math.isnan(val)), (
                f"{key}={val} should be NaN"
            )

    def test_market_nan_without_odds(self, sample_game):
        ext = NHLFeatureExtractor()
        features = ext.extract(sample_game, odds_df=None)
        assert math.isnan(features["opening_line"])
        assert math.isnan(features["implied_home_prob"])

    def test_goaltending_cumulative_fallback_stays_removed(self, sample_game, goalie_df):
        # ADR-025: goalie_df (season-cumulative, no date column) must never
        # produce values — only the strict-before PIT path may.
        ext = NHLFeatureExtractor()
        features = ext.extract(sample_game, goalie_df=goalie_df)
        assert math.isnan(features["home_starter_sv_pct"])
        assert math.isnan(features["away_starter_sv_pct"])

    def test_offense_wired_correctly(self, sample_game, games_df, skater_df):
        ext = NHLFeatureExtractor()
        features = ext.extract(
            sample_game,
            games_df=games_df,
            skater_df=skater_df,
        )
        assert not math.isnan(features["home_gf_per_game"])

    def test_defense_wired_correctly(self, sample_game, games_df, skater_df):
        ext = NHLFeatureExtractor()
        features = ext.extract(
            sample_game,
            games_df=games_df,
            skater_df=skater_df,
        )
        assert not math.isnan(features["home_ga_per_game"])


class TestNHLFeatureExtractorFeatureNames:
    def test_feature_names_sorted(self):
        ext = NHLFeatureExtractor()
        names = ext.feature_names()
        assert names == sorted(names)

    def test_feature_names_count(self):
        """Should have ~75 features across all groups."""
        ext = NHLFeatureExtractor()
        names = ext.feature_names()
        assert len(names) >= 60, f"Expected >=60 features, got {len(names)}"

    def test_no_duplicate_feature_names(self):
        ext = NHLFeatureExtractor()
        names = ext.feature_names()
        assert len(names) == len(set(names))

    def test_core_feature_names_excludes_supplementary(self):
        ext = NHLFeatureExtractor()
        core = set(ext.core_feature_names())
        supplementary = {
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
            "is_playoff_hunt",
        }
        assert core.isdisjoint(supplementary)

    def test_core_feature_names_is_subset_of_all(self):
        ext = NHLFeatureExtractor()
        all_names = set(ext.feature_names())
        core = set(ext.core_feature_names())
        assert core.issubset(all_names)

    def test_empty_features_dict_canonical(self):
        """_empty_features has all names as keys mapped to None."""
        ext = NHLFeatureExtractor()
        empty = ext._empty_features()
        assert all(v is None for v in empty.values())
        assert len(empty) == len(ext.feature_names())


class TestNHLFeatureExtractorSafeMerge:
    def test_safe_merge_catches_exception(self, sample_game):
        """A sub-extractor crash should not propagate."""
        ext = NHLFeatureExtractor()

        def bad_extract(*args, **kwargs):
            raise RuntimeError("intentional test failure")

        ext._goaltending.extract = bad_extract

        features = ext.extract(
            sample_game,
            goalie_df=pd.DataFrame({"x": [1]}),
        )
        # Goaltending features should be absent (safe_merge returned {})
        assert "home_starter_sv_pct" not in features
        # Situational should still be present
        assert features.get("home_ice_advantage") == 1.0

    def test_safe_merge_multiple_failures(self, sample_game):
        """Multiple extractor failures don't crash the orchestrator."""
        ext = NHLFeatureExtractor()

        def bad(*args, **kwargs):
            raise ValueError("boom")

        ext._goaltending.extract = bad
        ext._offense.extract = bad
        ext._defense.extract = bad

        features = ext.extract(sample_game)
        # Situational still runs
        assert "home_ice_advantage" in features

    def test_safe_merge_returns_empty_dict_on_exception(self):
        ext = NHLFeatureExtractor()
        result = ext._safe_merge("test", lambda: (_ for _ in ()).throw(RuntimeError("fail")))
        assert result == {}

    def test_safe_merge_passes_through_normal_result(self):
        ext = NHLFeatureExtractor()
        result = ext._safe_merge("test", lambda: {"feat_a": 1.0})
        assert result == {"feat_a": 1.0}

    def test_full_pipeline_with_all_data(self, sample_game, goalie_df, games_df, skater_df):
        """When all main DataFrames are provided, most features should be non-NaN."""
        ext = NHLFeatureExtractor()
        features = ext.extract(
            sample_game,
            games_df=games_df,
            goalie_df=goalie_df,
            skater_df=skater_df,
        )
        core = ext.core_feature_names()
        nan_core = [
            n
            for n in core
            if features.get(n) is None
            or (isinstance(features.get(n), float) and math.isnan(features[n]))
        ]
        # Allow some missing but majority should be non-NaN
        assert len(nan_core) < len(core) * 0.5, f"Too many NaN core features: {nan_core}"


class TestLeakyUnionAbsence:
    def test_no_leaky_key_from_any_extractor(self, sample_game, games_df, skater_df, goalie_df):
        """Panel round: cross-extractor union pin — none of the 9 removed
        leak-fed names may re-emerge from ANY sub-extractor."""
        ext = NHLFeatureExtractor()
        features = ext.extract(
            sample_game, games_df=games_df, skater_df=skater_df, goalie_df=goalie_df
        )
        removed = {
            "home_pp_pct",
            "away_pp_pct",
            "home_pp_goals_per_game",
            "away_pp_goals_per_game",
            "pp_pct_diff",
            "home_pk_pct",
            "away_pk_pct",
            "home_team_plus_minus",
            "away_team_plus_minus",
        }
        assert not (removed & set(features)), removed & set(features)
        assert not (removed & set(ext.feature_names())), removed & set(ext.feature_names())
