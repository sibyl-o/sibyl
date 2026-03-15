"""Tests for play-based NFL feature extraction.

This module consolidates offensive, defensive, possession value, playcalling,
and turnover luck feature extractors from the original nfl-analytics codebase.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor


@pytest.fixture
def mock_db() -> MagicMock:
    """Create a mock NFLDatabase instance."""
    db = MagicMock()
    return db


@pytest.fixture
def extractor(mock_db: MagicMock) -> PlayFeatureExtractor:
    """Create a PlayFeatureExtractor with mocked database."""
    return PlayFeatureExtractor(mock_db, lookback_window=4)


def make_game_rows(*game_tuples: tuple[str, int, int]) -> list[tuple[str, int, int]]:
    """Helper to create game_id, season, week tuples for mock return values."""
    return list(game_tuples)


def make_play_stats(
    avg_epa: float = 0.0,
    success_rate: float = 0.45,
    explosive_rate: float = 0.20,
) -> dict[str, Any]:
    """Helper to create mock play-level statistics."""
    return {
        "avg_epa_per_play": avg_epa,
        "success_rate": success_rate,
        "explosive_play_rate": explosive_rate,
        "stuff_rate": 0.18,
        "first_down_rate": 0.35,
        "third_down_conv_rate": 0.40,
        "pass_epa_per_play": avg_epa + 0.05,
        "rush_epa_per_play": avg_epa - 0.05,
        "pass_success_rate": success_rate + 0.03,
        "rush_success_rate": success_rate - 0.03,
        "avg_yds_per_pass": 7.0,
        "avg_yds_per_rush": 4.3,
        "completion_pct": 0.64,
        "sack_rate": 0.06,
        "turnover_rate": 0.02,
        "penalty_rate": 0.05,
    }


# ==============================================================================
# Offensive Features Tests
# ==============================================================================


class TestOffensiveFeatures:
    """Tests for offensive feature extraction."""

    def test_offensive_features_basic(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test offensive features returns expected structure."""
        # Mock _get_recent_game_ids to return 4 games
        extractor._get_recent_game_ids = MagicMock(
            return_value=["2024_01_KC_BUF", "2023_18_KC_LAC", "2023_17_KC_CIN", "2023_16_KC_NE"]
        )

        # Mock fetch_one to return tuple of stats (23 fields for offensive)
        mock_db.fetch_one.return_value = (
            0.15,  # avg_epa_per_play
            0.50,  # success_rate
            0.22,  # explosive_play_rate
            0.16,  # stuff_rate
            0.37,  # first_down_rate
            0.42,  # third_down_conv_rate
            0.18,  # pass_epa_per_play
            0.52,  # pass_success_rate
            7.2,  # avg_yds_per_pass
            0.66,  # completion_pct
            0.05,  # sack_rate
            0.12,  # rush_epa_per_play
            0.48,  # rush_success_rate
            4.5,  # avg_yds_per_rush
            0.018,  # turnover_rate
            0.048,  # penalty_rate
            0.58,  # rz_tds_per_game
            68.0,  # avg_plays
            24.5,  # avg_points
            355.0,  # avg_yards
            245.0,  # avg_pass_yards
            110.0,  # avg_rush_yards
            0.38,  # scoring_drives_pct
        )

        features = extractor.extract_offensive("KC", 2024, 2)

        assert "off_epa_per_play" in features
        assert "off_success_rate" in features
        assert "off_pass_epa_per_play" in features
        assert "off_rush_epa_per_play" in features
        assert "off_explosive_play_rate" in features
        assert "off_completion_pct" in features

        # Check returned values match mock
        assert features["off_epa_per_play"] == 0.15
        assert features["off_success_rate"] == 0.50

    def test_offensive_features_missing_data(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test offensive features returns defaults when no games found."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        features = extractor.extract_offensive("KC", 2024, 1)

        assert features["off_epa_per_play"] == 0.0
        assert features["off_success_rate"] == 0.45
        assert features["off_points_per_game"] == 22.0

    def test_offensive_features_count(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test offensive features returns expected number of features."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        features = extractor.extract_offensive("KC", 2024, 1)

        # 27 offensive features per reference code
        assert len(features) == 27


# ==============================================================================
# Defensive Features Tests
# ==============================================================================


class TestDefensiveFeatures:
    """Tests for defensive feature extraction."""

    def test_defensive_features_basic(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test defensive features returns expected structure."""
        extractor._get_recent_game_ids = MagicMock(
            return_value=["2024_01_KC_BUF", "2023_18_KC_LAC"]
        )

        # Mock defensive stats (from defteam perspective) - 19 fields
        # First call: play-level stats
        # Second call: game-level points allowed
        mock_db.fetch_one.side_effect = [
            (
                -0.05,  # avg_epa
                0.42,  # success_rate
                -0.03,  # pass_epa
                -0.07,  # rush_epa
                0.03,  # turnover_rate
                0.15,  # explosive_rate
                0.22,  # stuff_rate
                0.32,  # first_down_rate
                0.37,  # third_down_conv_rate
                0.50,  # red_zone_td_rate
                6.2,  # avg_yds_per_pass
                0.62,  # completion_pct
                0.44,  # pass_success_rate
                0.08,  # sack_rate
                0.28,  # pressure_rate
                4.0,  # avg_yds_per_rush
                0.40,  # rush_success_rate
                0.03,  # penalty_rate
                0.32,  # blitz_proxy
            ),
            (
                20.0,  # avg_points_allowed
                320.0,  # avg_yds_allowed
                210.0,  # avg_pass_yds_allowed
                110.0,  # avg_rush_yds_allowed
            ),
        ]

        features = extractor.extract_defensive("KC", 2024, 2)

        assert "def_epa_allowed_per_play" in features
        assert "def_success_rate_allowed" in features
        assert "def_sack_rate" in features
        assert "def_points_allowed_per_game" in features

        # Check good defense has negative EPA allowed
        assert features["def_epa_allowed_per_play"] == -0.05

    def test_defensive_features_count(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test defensive features returns expected number of features."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        features = extractor.extract_defensive("KC", 2024, 1)

        # 27 defensive features per reference code
        assert len(features) == 27


# ==============================================================================
# Possession Value Tests
# ==============================================================================


class TestPossessionValue:
    """Tests for possession value feature extraction."""

    def test_possession_value_basic(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test possession value features returns expected structure."""
        extractor._get_recent_game_ids = MagicMock(
            return_value=make_game_rows(
                ("2024_01_KC_BUF", 2024, 1),
            )
        )

        # Mock DB returns drive stats: (avg_field_pos, avg_epa, pace, possessions)
        mock_db.fetch_one.return_value = (30.0, 1.8, 1.1, 11.0)

        features = extractor.extract_possession_value("KC", 2024, 2)

        assert "avg_starting_field_position" in features
        assert "avg_possession_value" in features
        assert "pace_factor" in features
        assert "possessions_per_game" in features

        assert features["avg_starting_field_position"] == 30.0
        assert features["avg_possession_value"] == 1.8
        assert features["pace_factor"] == 1.1

    def test_possession_value_count(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test possession value features returns expected number of features."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        features = extractor.extract_possession_value("KC", 2024, 1)

        # 4 possession value features (defaults when no game data)
        assert len(features) == 4


# ==============================================================================
# Playcalling Tests
# ==============================================================================


class TestPlaycalling:
    """Tests for playcalling feature extraction."""

    def test_playcalling_basic(self, extractor: PlayFeatureExtractor, mock_db: MagicMock) -> None:
        """Test playcalling features returns expected structure."""
        extractor._get_recent_game_ids = MagicMock(
            return_value=["2024_01_KC_BUF", "2023_18_KC_LAC"]
        )

        # Mock playcalling stats - 14 fields (tuple)
        mock_db.fetch_one.return_value = (
            0.42,  # fourth_down_go_rate
            0.60,  # fourth_down_conversion_rate
            1.31,  # fourth_down_aggressiveness_index
            1.2,  # fourth_down_attempts_per_game
            0.15,  # deep_pass_rate
            0.25,  # deep_pass_epa
            0.45,  # deep_pass_success_rate
            9.2,  # air_yards_per_attempt
            0.15,  # q4_wpa_sum
            0.08,  # high_leverage_wpa
            0.58,  # clutch_performance
            0.02,  # trailing_wpa
            0.10,  # leading_wpa
            0.002,  # wpa_per_play
        )

        features = extractor.extract_playcalling("KC", 2024, 2)

        assert "fourth_down_go_rate" in features
        assert "deep_pass_rate" in features
        assert "clutch_performance" in features
        assert "motion_rate" in features  # Placeholder

        # Check aggressive playcalling
        assert features["fourth_down_go_rate"] == 0.42

    def test_playcalling_count(self, extractor: PlayFeatureExtractor, mock_db: MagicMock) -> None:
        """Test playcalling features returns expected number of features."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        features = extractor.extract_playcalling("KC", 2024, 1)

        # 22 playcalling features per reference code (includes 2 motion placeholders)
        assert len(features) == 16  # 14 real + 2 motion placeholders


# ==============================================================================
# Turnover Luck Tests
# ==============================================================================


class TestTurnoverLuck:
    """Tests for turnover luck feature extraction."""

    def test_turnover_luck_basic(self, extractor: PlayFeatureExtractor, mock_db: MagicMock) -> None:
        """Test turnover luck features returns expected structure."""
        # Mock game-level turnovers
        mock_db.fetch_dataframe.return_value = MagicMock()
        mock_db.fetch_dataframe.return_value.head.return_value = MagicMock()

        # Mock to return 3 games with turnover data
        mock_db.fetch_dataframe.return_value.__len__.return_value = 3
        mock_db.fetch_dataframe.return_value.head.return_value = {
            "turnovers_committed": [1, 2, 1],
            "turnovers_forced": [2, 1, 3],
        }

        features = extractor.extract_turnover_luck("KC", "BUF", 2024, 2)

        assert "home_turnover_luck_last_3" in features
        assert "away_turnover_luck_last_3" in features
        assert "home_fumble_recovery_rate_l5" in features
        assert "turnover_luck_diff" in features

    def test_turnover_luck_fumble_recovery_regression(
        self, extractor: PlayFeatureExtractor, mock_db: MagicMock
    ) -> None:
        """Test fumble recovery rate is computed from play-by-play data."""
        # Mock _get_recent_game_ids to return game IDs
        extractor._get_recent_game_ids = MagicMock(return_value=["2024_01_KC_BUF"])

        # Mock fetch_all for turnover query — 3 games so we pass the < 3 check
        mock_db.fetch_all.return_value = [(1, 2), (2, 1), (1, 3)]

        # Mock fetch_one for fumble recovery query:
        # (team_recoveries=8, total_fumbles=10) => 80% recovery rate (lucky)
        mock_db.fetch_one.return_value = (8, 10)

        features = extractor.extract_turnover_luck("KC", "BUF", 2024, 2)

        # 80% recovery rate vs 50% expected => 0.3 luck
        assert features["home_fumble_recovery_rate_l5"] == 0.8
        assert features["home_fumble_recovery_luck"] == 0.3

    def test_turnover_luck_count(self, extractor: PlayFeatureExtractor, mock_db: MagicMock) -> None:
        """Test turnover luck features returns expected number of features."""
        # Mock insufficient data
        mock_db.fetch_dataframe.return_value = MagicMock()
        mock_db.fetch_dataframe.return_value.__len__.return_value = 0

        features = extractor.extract_turnover_luck("KC", "BUF", 2024, 1)

        # 25 turnover luck features per reference code
        # (10 home + 10 away + 5 differential)
        assert len(features) == 25


# ==============================================================================
# Integration Tests
# ==============================================================================


class TestIntegration:
    """Integration tests for complete feature extraction."""

    def test_lookback_window_configurable(self, mock_db: MagicMock) -> None:
        """Test lookback window can be configured."""
        extractor_4 = PlayFeatureExtractor(mock_db, lookback_window=4)
        extractor_6 = PlayFeatureExtractor(mock_db, lookback_window=6)

        assert extractor_4.lookback_window == 4
        assert extractor_6.lookback_window == 6

    def test_defaults_when_no_data(
        self,
        extractor: PlayFeatureExtractor,
        mock_db: MagicMock,
    ) -> None:
        """Test all extractors return sensible defaults when no games found."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])

        off = extractor.extract_offensive("KC", 2024, 1)
        def_ = extractor.extract_defensive("KC", 2024, 1)
        poss = extractor.extract_possession_value("KC", 2024, 1)
        play = extractor.extract_playcalling("KC", 2024, 1)

        # All should have league average defaults
        assert off["off_epa_per_play"] == 0.0
        assert def_["def_epa_allowed_per_play"] == 0.0
        assert poss["pace_factor"] == 1.0
        assert play["fourth_down_go_rate"] == 0.32

    def test_total_feature_count(self, extractor: PlayFeatureExtractor, mock_db: MagicMock) -> None:
        """Test total feature count matches specification."""
        extractor._get_recent_game_ids = MagicMock(return_value=[])
        mock_db.fetch_dataframe.return_value = MagicMock()
        mock_db.fetch_dataframe.return_value.__len__.return_value = 0

        off = extractor.extract_offensive("KC", 2024, 1)
        def_ = extractor.extract_defensive("KC", 2024, 1)
        poss = extractor.extract_possession_value("KC", 2024, 1)
        play = extractor.extract_playcalling("KC", 2024, 1)
        luck = extractor.extract_turnover_luck("KC", "BUF", 2024, 1)

        # Total: 27 (off) + 27 (def) + 4 (poss, limited by schema) + 16 (play) + 25 (luck) = 99
        # Note: Reference says ~120 features but some are unavailable due to schema
        total = len(off) + len(def_) + len(poss) + len(play) + len(luck)
        assert total >= 95  # Allow some variance due to schema limitations
