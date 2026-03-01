"""Tests for FedWatch Kalshi-derived fallback."""

from __future__ import annotations

import pytest

from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher


class TestFromKalshiPrices:
    def test_basic_derivation(self):
        prices = {
            "KXRATECUTCOUNT-26DEC31-T1": 72,  # 72% prob of ≥1 cut
            "KXRATECUTCOUNT-26DEC31-T2": 45,  # 45% prob of ≥2 cuts
            "KXRATECUTCOUNT-26DEC31-T3": 20,  # 20% prob of ≥3 cuts
        }
        result = FedWatchFetcher.from_kalshi_prices(prices)
        assert result is not None
        assert result.next_meeting is not None
        assert abs(result.next_meeting.any_cut_prob - 0.72) < 0.01
        assert abs(result.next_meeting.hold_prob - 0.28) < 0.01
        # Expected cuts = P(≥1) + P(≥2) + P(≥3) = 0.72 + 0.45 + 0.20 = 1.37
        assert abs(result.year_end_expected_cuts - 1.37) < 0.01

    def test_empty_prices(self):
        assert FedWatchFetcher.from_kalshi_prices({}) is None

    def test_no_threshold_prices(self):
        prices = {"KXRATECUTCOUNT-26DEC31": 50}  # No -T suffix
        assert FedWatchFetcher.from_kalshi_prices(prices) is None

    def test_features_extraction(self):
        prices = {
            "KXRATECUTCOUNT-26DEC31-T1": 60,
            "KXRATECUTCOUNT-26DEC31-T2": 30,
        }
        result = FedWatchFetcher.from_kalshi_prices(prices)
        assert result is not None
        features = result.features()
        assert abs(features["fedwatch_cut_prob"] - 0.60) < 0.01
        assert abs(features["fedwatch_hold_prob"] - 0.40) < 0.01
        assert abs(features["fedwatch_year_end_cuts"] - 0.90) < 0.01

    def test_clamps_to_valid_range(self):
        prices = {"KXRATECUTCOUNT-26DEC31-T1": 0}  # 0 cents → edge case
        result = FedWatchFetcher.from_kalshi_prices(prices)
        assert result is not None
        assert 0.0 <= result.next_meeting.any_cut_prob <= 1.0

    def test_single_threshold(self):
        prices = {"KXRATECUTCOUNT-26DEC31-T1": 85}
        result = FedWatchFetcher.from_kalshi_prices(prices)
        assert result is not None
        assert abs(result.next_meeting.any_cut_prob - 0.85) < 0.01
