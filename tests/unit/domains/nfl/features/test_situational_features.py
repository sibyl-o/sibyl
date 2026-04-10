"""Unit tests for SituationalFeatureExtractor.

Tests primetime detection, coaching continuity, rest days, and injury features.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nfl.features.situational_features import SituationalFeatureExtractor


@pytest.fixture
def mock_db():
    """Mock NFLDatabase for testing."""
    db = MagicMock()
    return db


@pytest.fixture
def extractor(mock_db):
    """Create SituationalFeatureExtractor with mock database."""
    return SituationalFeatureExtractor(mock_db)


class TestPrimetimeDetection:
    """Test primetime game slot detection."""

    def test_thursday_night_football(self, extractor, mock_db):
        """TNF: Thursday 8pm ET."""
        # Thursday (day_of_week=4), 20:00 (8pm)
        mock_db.fetch_one.return_value = (
            "2024_01_KC_DET",
            datetime(2024, 9, 5, 20, 15, 0, tzinfo=UTC),  # Thursday 8:15pm
            4,  # DOW
            20,  # hour
        )

        features = extractor._primetime_features("2024_01_KC_DET")

        assert features["is_thursday_night"] == 1.0
        assert features["is_sunday_night"] == 0.0
        assert features["is_monday_night"] == 0.0
        assert features["is_primetime"] == 1.0
        assert features["game_slot"] == 1.0  # TNF = 1

    def test_sunday_night_football(self, extractor, mock_db):
        """SNF: Sunday 8:20pm ET."""
        # Sunday (day_of_week=0), 20:20 (8:20pm)
        mock_db.fetch_one.return_value = (
            "2024_01_KC_BAL",
            datetime(2024, 9, 8, 20, 20, 0, tzinfo=UTC),
            0,  # Sunday
            20,
        )

        features = extractor._primetime_features("2024_01_KC_BAL")

        assert features["is_thursday_night"] == 0.0
        assert features["is_sunday_night"] == 1.0
        assert features["is_monday_night"] == 0.0
        assert features["is_primetime"] == 1.0
        assert features["game_slot"] == 2.0  # SNF = 2

    def test_monday_night_football(self, extractor, mock_db):
        """MNF: Monday 8:15pm ET."""
        # Monday (day_of_week=1), 20:15 (8:15pm)
        mock_db.fetch_one.return_value = (
            "2024_01_SF_NYJ",
            datetime(2024, 9, 9, 20, 15, 0, tzinfo=UTC),
            1,  # Monday
            20,
        )

        features = extractor._primetime_features("2024_01_SF_NYJ")

        assert features["is_thursday_night"] == 0.0
        assert features["is_sunday_night"] == 0.0
        assert features["is_monday_night"] == 1.0
        assert features["is_primetime"] == 1.0
        assert features["game_slot"] == 3.0  # MNF = 3

    def test_late_afternoon_sunday(self, extractor, mock_db):
        """Late afternoon: Sunday 4:25pm ET."""
        # Sunday (day_of_week=0), 16:25 (4:25pm)
        mock_db.fetch_one.return_value = (
            "2024_01_KC_CIN",
            datetime(2024, 9, 8, 16, 25, 0, tzinfo=UTC),
            0,  # Sunday
            16,
        )

        features = extractor._primetime_features("2024_01_KC_CIN")

        assert features["is_thursday_night"] == 0.0
        assert features["is_sunday_night"] == 0.0
        assert features["is_monday_night"] == 0.0
        assert features["is_primetime"] == 0.0
        assert features["game_slot"] == 4.0  # LATE_AFTERNOON = 4

    def test_early_sunday(self, extractor, mock_db):
        """Early Sunday: Sunday 1:00pm ET."""
        # Sunday (day_of_week=0), 13:00 (1pm)
        mock_db.fetch_one.return_value = (
            "2024_01_KC_CLE",
            datetime(2024, 9, 8, 13, 0, 0, tzinfo=UTC),
            0,  # Sunday
            13,
        )

        features = extractor._primetime_features("2024_01_KC_CLE")

        assert features["is_thursday_night"] == 0.0
        assert features["is_sunday_night"] == 0.0
        assert features["is_monday_night"] == 0.0
        assert features["is_primetime"] == 0.0
        assert features["game_slot"] == 5.0  # EARLY_SUNDAY = 5

    def test_other_slot(self, extractor, mock_db):
        """Other slot (Saturday, international)."""
        # Saturday (day_of_week=6), 9:30am (London game)
        mock_db.fetch_one.return_value = (
            "2024_05_JAX_CHI",
            datetime(2024, 10, 13, 9, 30, 0, tzinfo=UTC),
            6,  # Saturday
            9,
        )

        features = extractor._primetime_features("2024_05_JAX_CHI")

        assert features["is_primetime"] == 0.0
        assert features["game_slot"] == 0.0  # OTHER = 0

    def test_missing_game(self, extractor, mock_db):
        """Handle missing game gracefully."""
        mock_db.fetch_one.return_value = None

        features = extractor._primetime_features("2099_99_XXX_YYY")

        assert features["is_primetime"] == 0.0
        assert features["game_slot"] == 0.0


class TestCoachingFeatures:
    """Test coaching continuity features."""

    def test_oc_continuity_same(self, extractor, mock_db):
        """OC continuity: same coordinator as last season."""
        # Mock OC query
        mock_db.fetch_one.return_value = ("Andy Reid", "Andy Reid", 1)

        features = extractor._coaching_features("KC", 2024)

        assert features["oc_continuity"] == 1.0
        assert features["oc_new"] == 0.0

    def test_oc_continuity_new(self, extractor, mock_db):
        """OC continuity: new coordinator."""
        # Mock OC query (new OC)
        mock_db.fetch_one.return_value = ("Shane Steichen", "Brian Daboll", 0)

        features = extractor._coaching_features("PHI", 2024)

        assert features["oc_continuity"] == 0.0
        assert features["oc_new"] == 1.0

    def test_dc_continuity_same(self, extractor, mock_db):
        """DC continuity: same coordinator."""
        # Mock DC query (3 calls: OC, DC, HC)
        mock_db.fetch_one.side_effect = [
            ("Andy Reid", "Andy Reid", 1),  # OC query
            ("Steve Spagnuolo", "Steve Spagnuolo", 1),  # DC query
            ("Andy Reid", "Andy Reid", 1),  # HC query
        ]

        features = extractor._coaching_features("KC", 2024)

        assert features["dc_continuity"] == 1.0
        assert features["dc_new"] == 0.0

    def test_dc_continuity_new(self, extractor, mock_db):
        """DC continuity: new coordinator."""
        mock_db.fetch_one.side_effect = [
            ("Andy Reid", "Andy Reid", 1),  # OC
            ("Jim Schwartz", "Jonathan Gannon", 0),  # DC (new)
            ("Kevin Stefanski", "Kevin Stefanski", 1),  # HC
        ]

        features = extractor._coaching_features("CLE", 2024)

        assert features["dc_continuity"] == 0.0
        assert features["dc_new"] == 1.0

    def test_head_coach_new(self, extractor, mock_db):
        """New head coach flag."""
        mock_db.fetch_one.side_effect = [
            ("Shane Steichen", "Frank Reich", 0),  # OC
            ("Gus Bradley", "Gus Bradley", 1),  # DC
            ("Shane Steichen", "Frank Reich", 0),  # HC (new)
        ]

        features = extractor._coaching_features("IND", 2024)

        assert features["hc_new"] == 1.0

    def test_missing_coaching_data(self, extractor, mock_db):
        """Handle missing coaching data."""
        mock_db.fetch_one.return_value = None

        features = extractor._coaching_features("XXX", 2024)

        assert features["oc_continuity"] == 0.0
        assert features["dc_continuity"] == 0.0
        assert features["hc_new"] == 0.0


class TestRestFeatures:
    """Test rest and bye week features."""

    def test_normal_rest(self, extractor, mock_db):
        """Normal rest: 7 days since last game."""
        # Last game was week 5, this is week 6 → 7 days
        mock_db.fetch_one.return_value = (5,)  # last week played

        features = extractor._rest_features("KC", 2024, 6)

        assert features["days_since_last_game"] == 7.0
        assert features["is_short_week"] == 0.0
        assert features["is_long_week"] == 0.0
        assert features["is_post_bye"] == 0.0

    def test_short_week(self, extractor, mock_db):
        """Short week: Thursday game after Sunday."""
        # Last game was week 5, this is week 6 but only 4 days (TNF)
        mock_db.fetch_one.side_effect = [
            (5,),  # last week played
            (4,),  # current DOW = Thursday
            (0,),  # previous DOW = Sunday
        ]

        features = extractor._rest_features("KC", 2024, 6)

        # Days computed as: 7 - 3 = 4 (Thursday vs Sunday)
        assert features["is_short_week"] == 1.0
        assert features["is_long_week"] == 0.0

    def test_bye_week_recovery(self, extractor, mock_db):
        """Bye week: 14 days since last game."""
        # Last game was week 4, this is week 6 (bye in week 5)
        mock_db.fetch_one.side_effect = [
            (4,),  # last week played
            (0,),  # current DOW = Sunday
            (0,),  # previous DOW = Sunday
        ]

        features = extractor._rest_features("KC", 2024, 6)

        assert features["days_since_last_game"] == 14.0
        assert features["is_long_week"] == 1.0
        assert features["is_post_bye"] == 1.0

    def test_season_opener(self, extractor, mock_db):
        """Season opener: no previous game — treated as long rest."""
        mock_db.fetch_one.return_value = None

        features = extractor._rest_features("KC", 2024, 1)

        # Week 1 gets 10.0 days (long rest proxy) and is_long_week=1.0
        assert features["days_since_last_game"] == 10.0
        assert features["is_short_week"] == 0.0
        assert features["is_post_bye"] == 0.0

    def test_mini_bye(self, extractor, mock_db):
        """Mini bye: Monday night to next Sunday."""
        # Last game was week 5 (Monday), this is week 6 (Sunday), 6 days rest
        mock_db.fetch_one.side_effect = [
            (5,),  # last week
            (0,),  # current game is Sunday
            (1,),  # previous game was Monday (DOW=1)
        ]

        features = extractor._rest_features("KC", 2024, 6)

        # 7 - 1 = 6 days (Monday to Sunday)
        assert features["days_since_last_game"] == 6.0


class TestInjuryFeatures:
    """Test injury-related features."""

    def test_no_injuries(self, extractor, mock_db):
        """No injuries: all features at baseline."""
        mock_db.fetch_all.return_value = []  # No injury records

        features = extractor._injury_features("KC", 2024, 6)

        assert features["injury_severity"] == 0.0
        assert features["qb_out"] == 0.0
        assert features["key_position_injuries"] == 0.0

    def test_qb_injury_questionable(self, extractor, mock_db):
        """Questionable QB: not flagged as out (usually plays)."""
        mock_db.fetch_all.return_value = [
            ("Patrick Mahomes", "QB", "questionable", "ankle"),
        ]

        features = extractor._injury_features("KC", 2024, 6)

        assert features["qb_out"] == 0.0  # Questionable QBs usually play
        assert features["injury_severity"] > 0.0

    def test_qb_injury_out(self, extractor, mock_db):
        """QB out: major impact, flagged as out."""
        mock_db.fetch_all.return_value = [
            ("Patrick Mahomes", "QB", "out", "ankle"),
        ]

        features = extractor._injury_features("KC", 2024, 6)

        assert features["qb_out"] == 1.0  # Out QBs are flagged
        assert features["injury_severity"] > 0.0
        assert features["key_position_injuries"] > 0.0

    def test_qb_injury_doubtful(self, extractor, mock_db):
        """Doubtful QB: flagged as out (rarely plays)."""
        mock_db.fetch_all.return_value = [
            ("Patrick Mahomes", "QB", "doubtful", "ankle"),
        ]

        features = extractor._injury_features("KC", 2024, 6)

        assert features["qb_out"] == 1.0  # Doubtful QBs are flagged
        assert features["injury_severity"] > 0.0
        assert features["key_position_injuries"] > 0.0

    def test_multiple_injuries(self, extractor, mock_db):
        """Multiple injuries: cumulative severity."""
        mock_db.fetch_all.return_value = [
            ("Player A", "WR", "out", "hamstring"),
            ("Player B", "OL", "doubtful", "knee"),
            ("Player C", "CB", "questionable", "ankle"),
        ]

        features = extractor._injury_features("KC", 2024, 6)

        assert features["injury_severity"] > 0.0
        assert features["key_position_injuries"] > 0.0

    def test_injury_severity_weights(self, extractor, mock_db):
        """Test injury severity weighting by status."""
        # Out > Doubtful > Questionable
        mock_db.fetch_all.return_value = [
            ("Player A", "WR", "out", "acl"),  # Severity weight higher
        ]

        features_out = extractor._injury_features("KC", 2024, 6)

        mock_db.fetch_all.return_value = [
            ("Player B", "WR", "questionable", "ankle"),  # Lower weight
        ]

        features_q = extractor._injury_features("KC", 2024, 6)

        assert features_out["injury_severity"] > features_q["injury_severity"]


class TestExtractIntegration:
    """Test full extract() integration."""

    def test_extract_all_features(self, extractor, mock_db):
        """Extract all 27 features at once."""
        # Mock all database calls
        mock_db.fetch_one.side_effect = [
            # Primetime query
            (
                "2024_06_KC_BUF",
                datetime(2024, 10, 13, 20, 20, 0, tzinfo=UTC),
                0,  # Sunday
                20,  # 8pm
            ),
            # Home coaching (3 queries: OC, DC, HC)
            ("Eric Bieniemy", "Eric Bieniemy", 1),
            ("Steve Spagnuolo", "Steve Spagnuolo", 1),
            ("Andy Reid", "Andy Reid", 1),
            # Away coaching (3 queries: OC, DC, HC)
            ("Ken Dorsey", "Brian Daboll", 0),
            ("Leslie Frazier", "Leslie Frazier", 1),
            ("Sean McDermott", "Sean McDermott", 1),
            # Home rest (3 queries: last week, current DOW, prev DOW)
            (5,),
            (0,),  # Sunday
            (0,),  # Sunday
            # Away rest (3 queries: last week, current DOW, prev DOW)
            (5,),
            (0,),  # Sunday
            (0,),  # Sunday
        ]

        # Mock injury queries
        mock_db.fetch_all.side_effect = [
            [],  # KC injuries
            [],  # BUF injuries
        ]

        features = extractor.extract("KC", "BUF", 2024, 6)

        # Should have 27 features
        assert len(features) == 27

        # Primetime features (9)
        assert "is_thursday_night" in features
        assert "is_sunday_night" in features
        assert "is_monday_night" in features
        assert "is_primetime" in features
        assert "game_slot" in features
        assert "is_early_sunday" in features
        assert "is_late_afternoon" in features
        assert "is_national_broadcast" in features
        assert "is_tnf_home_disadvantage" in features

        # Coaching features (9: 3 home + 3 away + 3 differential)
        assert "home_oc_continuity" in features
        assert "home_dc_continuity" in features
        assert "home_hc_new" in features
        assert "away_oc_continuity" in features
        assert "away_dc_continuity" in features
        assert "away_hc_new" in features
        assert "coaching_stability_diff" in features
        assert "oc_continuity_diff" in features
        assert "dc_continuity_diff" in features

        # Rest features (6: 3 home + 3 away)
        assert "home_days_since_last_game" in features
        assert "home_is_short_week" in features
        assert "home_is_post_bye" in features
        assert "away_days_since_last_game" in features
        assert "away_is_short_week" in features
        assert "away_is_post_bye" in features

        # Injury features (3)
        assert "home_injury_severity" in features
        assert "away_injury_severity" in features
        assert "injury_advantage" in features

    def test_extract_primetime_tnf(self, extractor, mock_db):
        """TNF game should set is_thursday_night and is_tnf_home_disadvantage."""
        mock_db.fetch_one.side_effect = [
            # Primetime query (Thursday night)
            (
                "2024_01_KC_DET",
                datetime(2024, 9, 5, 20, 15, 0, tzinfo=UTC),
                4,  # Thursday
                20,
            ),
        ] + [None] * 20  # Rest of queries

        mock_db.fetch_all.side_effect = [[], []]  # No injuries

        features = extractor.extract("KC", "DET", 2024, 1)

        assert features["is_thursday_night"] == 1.0
        assert features["is_primetime"] == 1.0
        assert features["is_tnf_home_disadvantage"] == 1.0
        assert features["game_slot"] == 1.0  # TNF
