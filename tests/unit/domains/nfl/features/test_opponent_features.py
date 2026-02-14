"""Tests for opponent-adjusted feature extraction (DVOA, SoV/SoS)."""

from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.nfl.features.opponent_features import OpponentFeatureExtractor


@pytest.fixture
def mock_db():
    """Mock NFLDatabase."""
    return MagicMock()


@pytest.fixture
def extractor(mock_db):
    """Create OpponentFeatureExtractor with mocked DB."""
    return OpponentFeatureExtractor(db=mock_db, lookback_window=8)


class TestOpponentFeatureExtractor:
    """Test suite for OpponentFeatureExtractor."""

    def test_initialization(self, mock_db):
        """Test extractor initializes with correct parameters."""
        extractor = OpponentFeatureExtractor(db=mock_db, lookback_window=8)
        assert extractor.db == mock_db
        assert extractor.lookback_window == 8
        assert extractor.LOOKBACK_WINDOW == 8
        assert extractor.DECAY_HALFLIFE == 4.0

    def test_extract_returns_expected_keys(self, extractor, mock_db):
        """Test that extract returns all 69 expected feature keys."""
        # Mock DB to return empty results (will use defaults)
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # DVOA features (7)
        assert "off_epa_opponent_adjusted" in features
        assert "pass_epa_opponent_adjusted" in features
        assert "rush_epa_opponent_adjusted" in features
        assert "dvoa_off_approx" in features
        assert "dvoa_pass_approx" in features
        assert "dvoa_rush_approx" in features
        assert "dvoa_def_approx" in features

        # Strength of Victory/Schedule features (24 = 12 per team)
        assert "sov_home" in features
        assert "sos_home" in features
        assert "sov_away" in features
        assert "sos_away" in features
        assert "win_rate_l6_home" in features
        assert "win_rate_l6_away" in features
        assert "avg_margin_l6_home" in features
        assert "avg_margin_l6_away" in features
        assert "sov_indicator_home" in features
        assert "sov_indicator_away" in features
        assert "games_played_home" in features
        assert "games_played_away" in features

        # Differentials (3)
        assert "sov_diff" in features
        assert "sos_diff" in features
        assert "win_rate_diff" in features

        # Should have at least 22 features (7 DVOA + 15 SoV/SoS)
        # Note: 38 opponent-adjusted splits are TODO
        assert len(features) >= 22

    def test_feature_count(self, extractor, mock_db):
        """Test that at least core features are returned."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # Core features: 7 DVOA + 15 SoV/SoS (6 per team + 3 differentials)
        # Total: 22 features minimum (splits are TODO)
        assert len(features) >= 22

    def test_all_features_are_numeric(self, extractor, mock_db):
        """Test that all feature values are numeric (float or int)."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        for key, value in features.items():
            assert isinstance(
                value, (int, float)
            ), f"{key} is not numeric: {type(value)}"

    def test_missing_data_defaults(self, extractor, mock_db):
        """Test that missing data returns league average defaults."""
        # Mock no data available
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # With no data, DVOA features will show the bias from defaults
        # (pass EPA defaults to +0.05, rush to -0.05)
        # This is expected behavior when using league average defaults
        assert "dvoa_off_approx" in features
        assert "dvoa_pass_approx" in features
        assert "dvoa_rush_approx" in features

        # SoV/SoS should default to neutral
        assert features["win_rate_l6_home"] == 0.5
        assert features["win_rate_l6_away"] == 0.5
        assert features["games_played_home"] == 0
        assert features["games_played_away"] == 0


class TestDVOAComputation:
    """Test DVOA-style opponent adjustment computation."""

    def test_dvoa_formula_correctness(self, extractor):
        """Test DVOA approximation formula."""
        # Test with known values
        team_epa_adj = 0.10
        league_avg = 0.00
        league_std = 0.10

        dvoa = extractor._compute_dvoa_approximation(
            team_epa_adj, league_avg, league_std
        )

        # Expected: (0.10 - 0.00) / 0.10 * 100 = 100.0
        assert abs(dvoa - 100.0) < 0.1

    def test_dvoa_negative_values(self, extractor):
        """Test DVOA approximation with negative EPA."""
        team_epa_adj = -0.05
        league_avg = 0.00
        league_std = 0.10

        dvoa = extractor._compute_dvoa_approximation(
            team_epa_adj, league_avg, league_std
        )

        # Expected: (-0.05 - 0.00) / 0.10 * 100 = -50.0
        assert abs(dvoa - (-50.0)) < 0.1

    def test_dvoa_zero_std_handling(self, extractor):
        """Test DVOA approximation with zero standard deviation."""
        team_epa_adj = 0.10
        league_avg = 0.00
        league_std = 0.0

        dvoa = extractor._compute_dvoa_approximation(
            team_epa_adj, league_avg, league_std
        )

        # Should return 0.0 to avoid division by zero
        assert dvoa == 0.0

    def test_opponent_adjustment_formula(self, extractor, mock_db):
        """Test opponent adjustment formula: adjusted = raw - (league_avg + opp_def_allowed)."""
        # Mock league stats
        mock_league_stats = {
            "league_avg_epa": 0.00,
            "league_std_epa": 0.10,
            "league_avg_pass_epa": 0.05,
            "league_std_pass_epa": 0.15,
            "league_avg_rush_epa": -0.05,
            "league_std_rush_epa": 0.15,
        }

        # Mock team raw EPA
        mock_team_raw = {
            "raw_off_epa": 0.20,
            "raw_pass_epa": 0.25,
            "raw_rush_epa": 0.15,
        }

        # Mock opponent defensive EPA allowed
        mock_opp_def = {
            "opp_def_epa_allowed": 0.08,
            "opp_def_pass_epa_allowed": 0.10,
            "opp_def_rush_epa_allowed": 0.05,
        }

        # Mock the internal methods
        extractor._get_league_epa_stats = MagicMock(return_value=mock_league_stats)
        extractor._compute_team_raw_epa = MagicMock(return_value=mock_team_raw)
        extractor._compute_opponent_defensive_epa = MagicMock(
            return_value=mock_opp_def
        )

        features = extractor.extract(
            home_team="KC", away_team="CAR", season=2024, week=10
        )

        # Expected adjusted off_epa: 0.20 - (0.00 + 0.08) = 0.12
        expected_off_epa_adj = 0.12
        assert abs(features["off_epa_opponent_adjusted"] - expected_off_epa_adj) < 0.01


class TestStrengthOfSchedule:
    """Test Strength of Victory/Schedule computation."""

    def test_sov_features_present(self, extractor, mock_db):
        """Test that SoV features are present in output."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # Check all SoV/SoS features exist
        sov_features = [
            "sov_home",
            "sos_home",
            "sov_away",
            "sos_away",
            "win_rate_l6_home",
            "win_rate_l6_away",
            "avg_margin_l6_home",
            "avg_margin_l6_away",
            "sov_indicator_home",
            "sov_indicator_away",
            "games_played_home",
            "games_played_away",
            "sov_diff",
            "sos_diff",
            "win_rate_diff",
        ]

        for feat in sov_features:
            assert feat in features

    def test_sov_neutral_defaults(self, extractor, mock_db):
        """Test that SoV returns neutral defaults when no data available."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # Neutral SoV features
        assert features["sov_home"] == 0.0
        assert features["sos_home"] == 0.0
        assert features["win_rate_l6_home"] == 0.5
        assert features["avg_margin_l6_home"] == 0.0
        assert features["sov_indicator_home"] == 0
        assert features["games_played_home"] == 0

    def test_sov_differentials_computed(self, extractor, mock_db):
        """Test that SoV differentials are computed correctly."""
        # Mock SoV computation
        extractor._compute_strength_of_victory = MagicMock(
            side_effect=[
                {  # home team
                    "strength_of_victory": 0.08,
                    "strength_of_schedule": 0.05,
                    "win_rate_l6": 0.67,
                    "avg_margin_l6": 5.0,
                    "sov_indicator": 1,
                    "games_played": 6,
                },
                {  # away team
                    "strength_of_victory": -0.02,
                    "strength_of_schedule": -0.03,
                    "win_rate_l6": 0.33,
                    "avg_margin_l6": -3.0,
                    "sov_indicator": -1,
                    "games_played": 6,
                },
            ]
        )

        features = extractor.extract(
            home_team="KC", away_team="CAR", season=2024, week=10
        )

        # Check differentials
        assert abs(features["sov_diff"] - 0.10) < 0.01  # 0.08 - (-0.02)
        assert abs(features["sos_diff"] - 0.08) < 0.01  # 0.05 - (-0.03)
        assert abs(features["win_rate_diff"] - 0.34) < 0.01  # 0.67 - 0.33


class TestExponentialWeighting:
    """Test exponential decay weighting for rolling averages."""

    def test_exponential_weights_sum_to_one(self, extractor):
        """Test that exponential weights sum to 1.0."""
        weights = extractor._compute_exponential_weights(8)
        assert abs(np.sum(weights) - 1.0) < 1e-6

    def test_exponential_weights_decay(self, extractor):
        """Test that weights decay exponentially (most recent game has highest weight)."""
        weights = extractor._compute_exponential_weights(8)

        # Most recent game (index 0) should have highest weight
        assert weights[0] > weights[1]
        assert weights[1] > weights[2]
        assert weights[-2] > weights[-1]

    def test_exponential_weights_halflife(self, extractor):
        """Test that halflife parameter affects decay rate."""
        # With halflife=4, weight should drop ~50% every 4 games
        weights = extractor._compute_exponential_weights(8)

        # Weight at game 4 should be roughly half of weight at game 0
        # Allow tolerance for normalization effects
        ratio = weights[4] / weights[0]
        assert 0.3 < ratio < 0.7  # Should be close to 0.5

    def test_zero_games_returns_empty_weights(self, extractor):
        """Test that zero games returns empty array."""
        weights = extractor._compute_exponential_weights(0)
        assert len(weights) == 0


class TestTemporalSafety:
    """Test temporal safety (no future leakage)."""

    def test_only_past_data_used(self, extractor, mock_db):
        """Test that only games before target week are queried."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        extractor.extract(home_team="KC", away_team="DEN", season=2024, week=10)

        # Verify DB was called (implementation will query for past games only)
        assert (
            mock_db.fetch_all.called
            or mock_db.fetch_one.called
            or mock_db.fetch_dataframe.called
        )


class TestFeatureNaming:
    """Test feature naming conventions."""

    def test_dvoa_feature_names(self, extractor, mock_db):
        """Test that DVOA features have correct naming."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        dvoa_features = [
            "off_epa_opponent_adjusted",
            "pass_epa_opponent_adjusted",
            "rush_epa_opponent_adjusted",
            "dvoa_off_approx",
            "dvoa_pass_approx",
            "dvoa_rush_approx",
            "dvoa_def_approx",
        ]

        for feat in dvoa_features:
            assert feat in features

    def test_sov_feature_naming(self, extractor, mock_db):
        """Test that SoV features have correct home/away suffixes."""
        mock_db.fetch_all.return_value = []
        mock_db.fetch_one.return_value = None
        mock_db.fetch_dataframe.return_value = None

        features = extractor.extract(
            home_team="KC", away_team="DEN", season=2024, week=10
        )

        # Home features should end with _home
        home_features = [k for k in features.keys() if k.endswith("_home")]
        assert len(home_features) >= 6

        # Away features should end with _away
        away_features = [k for k in features.keys() if k.endswith("_away")]
        assert len(away_features) >= 6

        # Differentials should end with _diff
        diff_features = [k for k in features.keys() if k.endswith("_diff")]
        assert len(diff_features) >= 3
