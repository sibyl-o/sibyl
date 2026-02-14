"""Tests for synthetic feature extraction.

Tests the SyntheticFeatureExtractor which computes ~37 derived features
from base feature outputs (no direct DB access).
"""

import pytest

from sibyl.domains.nfl.features.synthetic_features import SyntheticFeatureExtractor


class TestSyntheticFeatureExtractor:
    """Test suite for SyntheticFeatureExtractor."""

    @pytest.fixture
    def extractor(self):
        """Create a SyntheticFeatureExtractor instance."""
        return SyntheticFeatureExtractor()

    @pytest.fixture
    def base_features(self):
        """Sample base features dict for testing."""
        return {
            # QB metrics
            "home_qb_any_a_4wk": 7.2,
            "away_qb_any_a_4wk": 5.5,
            # OL metrics (time to throw proxy)
            "home_ngs_time_to_throw": 2.9,
            "away_ngs_time_to_throw": 2.5,
            # Defensive EPA
            "home_def_pass_epa_allowed": 0.08,
            "home_def_rush_epa_allowed": -0.02,
            "away_def_pass_epa_allowed": 0.12,
            "away_def_rush_epa_allowed": 0.10,
            # Defensive consistency
            "home_def_epa_consistency_score": 0.85,
            "away_def_epa_consistency_score": 0.60,
            # Explosive play rates
            "home_off_explosive_play_rate": 0.12,
            "away_off_explosive_play_rate": 0.08,
            "home_def_explosive_play_rate_allowed": 0.09,
            "away_def_explosive_play_rate_allowed": 0.11,
            # Coaching metrics
            "home_oc_continuity": 1.0,
            "away_oc_continuity": 0.5,
            "home_dc_continuity": 1.0,
            "away_dc_continuity": 1.0,
            "home_off_epa_std_4wk": 0.15,
            "away_off_epa_std_4wk": 0.25,
            "home_def_epa_std_4wk": 0.10,
            "away_def_epa_std_4wk": 0.20,
            # Momentum metrics
            "home_off_epa_per_play": 0.15,
            "away_off_epa_per_play": 0.05,
            "home_off_success_rate": 0.48,
            "away_off_success_rate": 0.42,
            "home_def_sack_rate": 0.08,
            "away_def_sack_rate": 0.06,
            # Turnover luck
            "home_turnover_luck_last_3": 2.0,
            "away_turnover_luck_last_3": -1.5,
            # Research-driven
            "home_def_epa_allowed_per_play": -0.05,
            "away_def_epa_allowed_per_play": 0.02,
            "home_fourth_down_go_rate": 0.50,
            "away_fourth_down_go_rate": 0.20,
        }

    def test_extract_returns_dict(self, extractor, base_features):
        """Test that extract returns a dictionary."""
        result = extractor.extract(base_features)
        assert isinstance(result, dict)

    def test_extract_returns_expected_count(self, extractor, base_features):
        """Test that extract returns ~37 features."""
        result = extractor.extract(base_features)
        # Should be around 37 features (11 interaction + 11 momentum + 15 research)
        assert len(result) >= 35
        assert len(result) <= 40

    def test_qb_ol_synergy_positive_elite(self, extractor, base_features):
        """Test QB-OL synergy with elite QB and elite OL."""
        # Elite QB (7.2 > 6.0) and elite OL (2.9 > 2.7)
        result = extractor.extract(base_features)
        # Should be positive (both above average)
        assert result["syn_home_qb_ol_synergy"] > 0

    def test_qb_ol_synergy_negative_poor(self, extractor):
        """Test QB-OL synergy with poor QB and poor OL."""
        features = {
            "home_qb_any_a_4wk": 4.5,  # Below average
            "home_ngs_time_to_throw": 2.4,  # Below average
        }
        result = extractor.extract(features)
        # Should be positive (both below average, negative * negative)
        assert result["syn_home_qb_ol_synergy"] > 0

    def test_defensive_balance_balanced(self, extractor):
        """Test defensive balance with perfectly balanced defense."""
        features = {
            "home_def_pass_epa_allowed": 0.05,
            "home_def_rush_epa_allowed": 0.05,
            "home_def_epa_consistency_score": 0.80,
        }
        result = extractor.extract(features)
        # Should be near zero (balanced)
        assert abs(result["syn_home_defensive_balance_index"]) < 0.1

    def test_defensive_balance_unbalanced(self, extractor, base_features):
        """Test defensive balance with unbalanced defense."""
        # Home: pass 0.08, rush -0.02 (0.10 difference)
        result = extractor.extract(base_features)
        # Should be positive (unbalanced)
        assert result["syn_home_defensive_balance_index"] > 0

    def test_explosive_mismatch_calculation(self, extractor, base_features):
        """Test explosive mismatch ratio calculation."""
        result = extractor.extract(base_features)
        # home_off_explosive_play_rate / home_def_explosive_play_rate_allowed
        # 0.12 / 0.09 = 1.33 (home offense favored)
        assert result["syn_explosive_mismatch_home"] > 1.0
        # away: 0.08 / 0.11 = 0.73 (defense favored)
        assert result["syn_explosive_mismatch_away"] < 1.0

    def test_coaching_confidence_established(self, extractor, base_features):
        """Test coaching confidence with established coaching staff."""
        result = extractor.extract(base_features)
        # Home has full continuity and low variance
        assert result["syn_home_coaching_confidence"] > 0.7

    def test_coaching_confidence_new(self, extractor, base_features):
        """Test coaching confidence with new coaching staff."""
        result = extractor.extract(base_features)
        # Away has 50% continuity and high variance
        assert result["syn_away_coaching_confidence"] < 0.6

    def test_form_intensity_improving(self, extractor, base_features):
        """Test form intensity for improving team."""
        result = extractor.extract(base_features)
        # home_off_epa_per_play is positive and high
        assert result["mom_home_form_intensity"] > 0

    def test_form_intensity_declining(self, extractor, base_features):
        """Test form intensity for declining team."""
        result = extractor.extract(base_features)
        # away_off_epa_per_play is low
        assert result["mom_away_form_intensity"] < result["mom_home_form_intensity"]

    def test_pressure_consistency_calculation(self, extractor, base_features):
        """Test pressure consistency calculation."""
        result = extractor.extract(base_features)
        # home_def_sack_rate * home_def_epa_consistency_score
        # 0.08 * 0.85 = 0.068
        assert result["mom_home_pressure_consistency"] > 0.06
        assert result["mom_home_pressure_consistency"] < 0.08

    def test_turnover_momentum_positive(self, extractor, base_features):
        """Test turnover momentum with positive luck."""
        result = extractor.extract(base_features)
        # home_turnover_luck_last_3 * 4.0 = 2.0 * 4.0 = 8.0
        assert result["mom_home_turnover_momentum"] > 7.0

    def test_turnover_momentum_negative(self, extractor, base_features):
        """Test turnover momentum with negative luck."""
        result = extractor.extract(base_features)
        # away_turnover_luck_last_3 * 4.0 = -1.5 * 4.0 = -6.0
        assert result["mom_away_turnover_momentum"] < -5.0

    def test_nfelo_epa_weight_calculation(self, extractor, base_features):
        """Test nfelo EPA weighting (1.6:1.0 ratio)."""
        result = extractor.extract(base_features)
        # home: 0.15 * 0.6 + (-0.05) * 0.4 = 0.09 - 0.02 = 0.07
        assert result["res_home_nfelo_epa_weight"] > 0.06
        assert result["res_home_nfelo_epa_weight"] < 0.08

    def test_coaching_rationality_calculation(self, extractor, base_features):
        """Test coaching rationality calculation."""
        result = extractor.extract(base_features)
        # home_fourth_down_go_rate - LEAGUE_AVG_4TH_DOWN (0.50 - 0.15 = 0.35)
        # * home_off_success_rate (0.48) = 0.168
        assert result["res_home_coaching_rationality"] > 0.15

    def test_missing_base_features_use_defaults(self, extractor):
        """Test that missing base features use default values."""
        # Empty base features
        result = extractor.extract({})
        # Should not crash, should return features with defaults
        assert len(result) > 0
        # All values should be floats (no None)
        for value in result.values():
            assert isinstance(value, float)

    def test_partial_base_features_use_defaults(self, extractor):
        """Test that partially missing features use defaults."""
        # Only provide QB metrics
        features = {
            "home_qb_any_a_4wk": 7.0,
            "away_qb_any_a_4wk": 6.5,
        }
        result = extractor.extract(features)
        # Should compute features (some with defaults)
        assert "syn_home_qb_ol_synergy" in result
        assert isinstance(result["syn_home_qb_ol_synergy"], float)

    def test_all_feature_names_have_prefixes(self, extractor, base_features):
        """Test that all synthetic features have proper prefixes."""
        result = extractor.extract(base_features)
        # All features should start with syn_, mom_, or res_
        for key in result.keys():
            assert key.startswith(("syn_", "mom_", "res_"))

    def test_differential_features_computed(self, extractor, base_features):
        """Test that differential features are computed."""
        result = extractor.extract(base_features)
        # Check for diff features
        assert "syn_qb_ol_synergy_diff" in result
        assert "mom_form_intensity_diff" in result
        assert "res_nfelo_epa_weight_diff" in result
        # Diff should be home - away
        assert (
            result["syn_qb_ol_synergy_diff"]
            == result["syn_home_qb_ol_synergy"] - result["syn_away_qb_ol_synergy"]
        )

    def test_feature_values_are_floats(self, extractor, base_features):
        """Test that all feature values are floats."""
        result = extractor.extract(base_features)
        for value in result.values():
            assert isinstance(value, float)

    def test_no_nan_or_inf_values(self, extractor, base_features):
        """Test that no NaN or Inf values are produced."""
        import math

        result = extractor.extract(base_features)
        for key, value in result.items():
            assert not math.isnan(value), f"NaN value for {key}"
            assert not math.isinf(value), f"Inf value for {key}"

    def test_extract_is_deterministic(self, extractor, base_features):
        """Test that extract produces deterministic results."""
        result1 = extractor.extract(base_features)
        result2 = extractor.extract(base_features)
        # Same input should produce identical output
        assert result1 == result2

    def test_feature_count_consistency(self, extractor, base_features):
        """Test that feature count is consistent across calls."""
        result1 = extractor.extract(base_features)
        result2 = extractor.extract({})
        # Both should return same number of features
        assert len(result1) == len(result2)
