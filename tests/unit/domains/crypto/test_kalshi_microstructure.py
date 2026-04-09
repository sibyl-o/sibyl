"""Tests for Kalshi prediction market microstructure features."""

import math

from sibyl.domains.crypto.features.kalshi_microstructure import (
    FEATURE_NAMES,
    extract_kalshi_features,
)


class TestExtractKalshiFeatures:
    def test_all_features_returned(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=1000,
            open_interest=500,
        )
        for name in FEATURE_NAMES:
            assert name in result

    def test_spread_cents(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=100,
            open_interest=50,
        )
        assert result["kalshi_spread_cents"] == 10.0

    def test_book_imbalance_balanced(self):
        """Equal bid/ask strength → imbalance near 0."""
        result = extract_kalshi_features(
            yes_bid=50,
            yes_ask=51,
            mid=50,
            spread=1,
            volume_24h=100,
            open_interest=50,
        )
        # bid_strength=50, ask_strength=49 → slight positive
        assert -0.1 < result["kalshi_book_imbalance"] < 0.1

    def test_book_imbalance_bullish(self):
        """Strong bid → positive imbalance."""
        result = extract_kalshi_features(
            yes_bid=80,
            yes_ask=85,
            mid=82,
            spread=5,
            volume_24h=100,
            open_interest=50,
        )
        # bid_strength=80, ask_strength=15 → positive
        assert result["kalshi_book_imbalance"] > 0.5

    def test_book_imbalance_bearish(self):
        """Weak bid → negative imbalance."""
        result = extract_kalshi_features(
            yes_bid=10,
            yes_ask=15,
            mid=12,
            spread=5,
            volume_24h=100,
            open_interest=50,
        )
        # bid_strength=10, ask_strength=85 → negative
        assert result["kalshi_book_imbalance"] < -0.5

    def test_mid_distance_with_model_prob(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=100,
            open_interest=50,
            model_prob_cents=65.0,
        )
        assert result["kalshi_mid_distance"] == 15.0  # 65 - 50

    def test_mid_distance_without_model_prob(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=100,
            open_interest=50,
        )
        assert math.isnan(result["kalshi_mid_distance"])

    def test_volume_rank_high(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=10000,
            open_interest=5000,
        )
        assert result["kalshi_volume_rank"] >= 0.9

    def test_volume_rank_zero(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=0,
            open_interest=0,
        )
        assert result["kalshi_volume_rank"] == 0.0

    def test_oi_ratio(self):
        result = extract_kalshi_features(
            yes_bid=45,
            yes_ask=55,
            mid=50,
            spread=10,
            volume_24h=100,
            open_interest=500,
        )
        assert result["kalshi_oi_ratio"] == 5.0

    def test_spread_tightness_tight(self):
        result = extract_kalshi_features(
            yes_bid=49,
            yes_ask=51,
            mid=50,
            spread=2,
            volume_24h=100,
            open_interest=50,
        )
        assert result["kalshi_spread_tightness"] > 0.3

    def test_spread_tightness_wide(self):
        result = extract_kalshi_features(
            yes_bid=30,
            yes_ask=70,
            mid=50,
            spread=40,
            volume_24h=100,
            open_interest=50,
        )
        assert result["kalshi_spread_tightness"] < 0.05

    def test_zero_spread(self):
        result = extract_kalshi_features(
            yes_bid=50,
            yes_ask=50,
            mid=50,
            spread=0,
            volume_24h=100,
            open_interest=50,
        )
        assert result["kalshi_spread_tightness"] == 1.0

    def test_feature_count(self):
        assert len(FEATURE_NAMES) == 6
