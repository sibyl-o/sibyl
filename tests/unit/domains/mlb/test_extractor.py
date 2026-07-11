"""Tests for MLBFeatureExtractor orchestrator."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.mlb.features.extractor import MLBFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "game_id": 1001,
        "home_team": "NYY",
        "away_team": "BOS",
        "season": 2025,
        "game_date": date(2025, 7, 1),
        "home_starter_id": 123,
        "away_starter_id": 789,
        "day_night": "N",
        "doubleheader": "N",
        "game_number": 1,
        "series_game_number": 1,
    }


@pytest.fixture()
def pitching_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [123, 789],
            "team": ["NYY", "BOS"],
            "era": [3.50, 2.80],
            "whip": [1.10, 0.95],
            "k9": [9.5, 11.0],
            "bb9": [2.5, 2.0],
            "fip": [3.30, 2.60],
            "ip": [180.0, 200.0],
            "gs": [30, 32],
            "season": [2025, 2025],
        }
    )


@pytest.fixture()
def batting_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "player_id": [1, 2],
            "team": ["NYY", "BOS"],
            "season": [2025, 2025],
            "pa": [500, 500],
            "ab": [450, 450],
            "hits": [135, 140],
            "hr": [30, 35],
            "bb": [60, 55],
            "so": [100, 95],
            "avg": [0.300, 0.311],
            "obp": [0.380, 0.385],
            "slg": [0.520, 0.540],
            "ops": [0.900, 0.925],
        }
    )


@pytest.fixture()
def rosters_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "season": [2025, 2025, 2025, 2025],
            "team": ["NYY", "NYY", "BOS", "BOS"],
            "player_id": [123, 456, 789, 111],
            "full_name": ["P1", "P2", "P3", "P4"],
            "position": ["SP", "RP", "SP", "RP"],
            "status": ["Active", "10-Day IL", "Active", "Active"],
        }
    )


class TestMLBFeatureExtractor:
    def test_extract_returns_all_feature_groups(
        self, sample_game, pitching_df, batting_df, rosters_df
    ):
        ext = MLBFeatureExtractor()
        features = ext.extract(
            sample_game,
            pitching_df=pitching_df,
            batting_df=batting_df,
            rosters_df=rosters_df,
        )
        # Spot-check one feature from each group. The season-cumulative
        # pitching/batting families are REMOVED (ADR-025 leakage fix) — pin
        # their absence so a re-wire can't slip back in silently.
        assert "home_starter_era" not in features  # leaky family removed
        assert "home_team_ops" not in features  # leaky family removed
        assert "home_starter_era_14g" in ext.feature_names()  # honest twin
        assert "home_field" in features  # situational
        assert "home_win_streak" in features  # momentum
        assert "home_il_count" in features  # injuries
        assert "opening_consensus" in features  # market (ADR-025 opening-only)
        assert "home_days_rest" in features  # rest
        assert "park_factor_runs" in features  # park

    def test_feature_names_sorted(self):
        ext = MLBFeatureExtractor()
        names = ext.feature_names()
        assert names == sorted(names)

    def test_feature_names_count(self):
        """~103 features across 10 groups (leaky pitching/batting removed, ADR-025)."""
        ext = MLBFeatureExtractor()
        names = ext.feature_names()
        assert len(names) >= 95, f"Expected >=95 features, got {len(names)}"
        assert "home_starter_era" not in names
        assert "home_team_ops" not in names

    def test_core_feature_names_excludes_supplementary(self):
        ext = MLBFeatureExtractor()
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
            "home_starter_whiff_pct",
            "away_starter_whiff_pct",
            "home_team_xwoba",
            "away_team_xwoba",
            "home_barrel_pct",
            "away_barrel_pct",
            "home_hard_hit_pct",
            "away_hard_hit_pct",
            "home_avg_exit_velo",
            "away_avg_exit_velo",
            "home_xwoba_diff",
            "away_xwoba_diff",
            "home_games_back",
            "away_games_back",
        }
        assert core.isdisjoint(supplementary)

    def test_safe_merge_catches_exception(self, sample_game):
        """A sub-extractor crash should not propagate — other groups still run."""
        ext = MLBFeatureExtractor()

        # Poison the rolling extractor to always raise
        def bad_extract(*args, **kwargs):
            raise RuntimeError("intentional test failure")

        ext._rolling.extract = bad_extract

        features = ext.extract(
            sample_game,
            game_pitching_df=pd.DataFrame({"x": [1]}),
        )
        # Rolling features should be absent (safe_merge returned {})
        assert "home_starter_era_14g" not in features
        # But situational should still be present (home_field always 1.0)
        assert features.get("home_field") == 1.0

    def test_all_nan_when_no_data(self, sample_game):
        """With all DataFrames None, data-dependent features are NaN.

        Constant situational flags (home_field, day_night, is_doubleheader,
        game_number, games_into_series, is_september, days_to_deadline) are
        derived from the game dict itself, not from any external DataFrame,
        so they are always populated.  Park factors are derived from
        the game's home_team, so they are always populated for known teams.
        """
        _ALWAYS_POPULATED = {
            "home_field",
            "day_night",
            "is_doubleheader",
            "game_number",
            "games_into_series",
            "is_september",
            "days_to_deadline",
            "is_interleague",
            # Park factors from static JSON, keyed by home_team
            "park_factor_runs",
            "park_factor_hr",
            "park_factor_hits",
            "park_handedness_lr",
            "park_altitude",
            # Weather dome flag derived from home_team (static lookup)
            "is_dome",
        }
        ext = MLBFeatureExtractor()
        features = ext.extract(sample_game)
        for key, val in features.items():
            if key in _ALWAYS_POPULATED:
                continue
            assert val is None or math.isnan(val), f"{key}={val} should be NaN"

    def test_market_nan_without_odds(self, sample_game):
        ext = MLBFeatureExtractor()
        features = ext.extract(sample_game, odds_df=None)
        assert math.isnan(features["opening_consensus"])
        assert math.isnan(features["opening_books_count"])

    def test_leaky_cumulative_families_stay_removed(self, sample_game, pitching_df, batting_df):
        # ADR-025: even when the season-cumulative frames are SUPPLIED, no
        # leaky feature may be emitted — the frames have no date column, so
        # any consumer is a look-ahead by construction. Supplying them also
        # raises a DeprecationWarning for straggler callers.
        ext = MLBFeatureExtractor()
        with pytest.warns(DeprecationWarning, match="ADR-025"):
            features = ext.extract(sample_game, pitching_df=pitching_df, batting_df=batting_df)
        for name in (
            "home_starter_fip",
            "home_starter_k9",
            "away_bullpen_era",
            "home_team_slg",
            "home_team_avg",
            "home_team_iso",
            "starter_fip_diff",
            "starter_k9_diff",
            "home_starter_era",
            "starter_era_diff",
            "home_bullpen_era",
            "home_team_ops",
            "home_team_obp",
            "home_starter_whiff_pct",
        ):
            assert name not in features, name

    def test_injuries_wired_correctly(self, sample_game, rosters_df):
        ext = MLBFeatureExtractor()
        features = ext.extract(sample_game, rosters_df=rosters_df)
        # NYY has one player on IL (456)
        assert features["home_il_count"] == pytest.approx(1.0)

    def test_situational_wired_correctly(self, sample_game):
        ext = MLBFeatureExtractor()
        features = ext.extract(sample_game)
        assert features["home_field"] == 1.0
        assert features["day_night"] == 1.0  # night game

    def test_no_duplicate_feature_names(self):
        ext = MLBFeatureExtractor()
        names = ext.feature_names()
        assert len(names) == len(set(names))

    def test_empty_features_dict_canonical(self):
        """_empty_features has all names as keys mapped to None."""
        ext = MLBFeatureExtractor()
        empty = ext._empty_features()
        assert all(v is None for v in empty.values())
        assert len(empty) == len(ext.feature_names())

    def test_full_pipeline_has_non_nan_for_core_features(
        self, sample_game, pitching_df, batting_df, rosters_df
    ):
        """When all main DataFrames are provided, core features should not be NaN."""
        # Build minimal games_df so win% + momentum compute
        games_rows = [
            {
                "season": 2025,
                "game_date": date(2025, 6, i + 1),
                "home_team": "NYY",
                "away_team": "BOS",
                "home_score": 5,
                "away_score": 3,
                "status": "Final",
            }
            for i in range(10)
        ]
        games_df = pd.DataFrame(games_rows)

        ext = MLBFeatureExtractor()
        features = ext.extract(
            sample_game,
            games_df=games_df,
            pitching_df=pitching_df,
            batting_df=batting_df,
            rosters_df=rosters_df,
        )

        core = ext.core_feature_names()
        nan_core = [
            n
            for n in core
            if features.get(n) is None
            or (isinstance(features.get(n), float) and math.isnan(features[n]))
        ]
        # Allow a few potentially missing (bullpen needs non-starter pitchers)
        # but the majority should be non-NaN
        assert len(nan_core) < len(core) * 0.5, f"Too many NaN core features: {nan_core}"
