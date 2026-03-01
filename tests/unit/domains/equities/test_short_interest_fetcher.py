"""Tests for ShortInterestFetcher (stubbed — FMP Premium)."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher


@pytest.fixture
def fetcher():
    return ShortInterestFetcher()


# ------------------------------------------------------------------ #
#  Stub fetch always returns []                                       #
# ------------------------------------------------------------------ #


class TestFetchShortInterest:
    @pytest.mark.asyncio
    async def test_fetch_returns_empty(self, fetcher):
        history = await fetcher.fetch_short_interest("AAPL", limit=24)
        assert history == []

    @pytest.mark.asyncio
    async def test_close_is_noop(self, fetcher):
        await fetcher.close()  # Should not raise


# ------------------------------------------------------------------ #
#  Signal computation (unchanged — handles empty input)               #
# ------------------------------------------------------------------ #


class TestComputeShortSignals:
    def test_empty_history(self):
        signals = ShortInterestFetcher.compute_short_signals([])
        assert signals["short_pct_float"] == 0.0
        assert signals["short_change_30d"] == 0.0
        assert signals["days_to_cover"] == 0.0

    def test_with_data(self):
        history = [
            {"short_interest": 10_000_000, "short_pct_float": 10.0, "days_to_cover": 2.0},
            {"short_interest": 8_000_000, "short_pct_float": 8.0, "days_to_cover": 1.6},
        ]
        signals = ShortInterestFetcher.compute_short_signals(history)
        assert signals["short_pct_float"] == 10.0
        assert signals["short_change_30d"] == 25.0
        assert signals["days_to_cover"] == 2.0

    def test_single_report(self):
        history = [
            {"short_interest": 5_000_000, "short_pct_float": 5.0, "days_to_cover": 1.0},
        ]
        signals = ShortInterestFetcher.compute_short_signals(history)
        assert signals["short_change_30d"] == 0.0
