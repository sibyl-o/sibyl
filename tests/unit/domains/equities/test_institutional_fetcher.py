"""Tests for InstitutionalFetcher (stubbed — FMP Premium)."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher


@pytest.fixture
def fetcher():
    return InstitutionalFetcher()


# ------------------------------------------------------------------ #
#  Stub fetch always returns []                                       #
# ------------------------------------------------------------------ #


class TestFetchInstitutional:
    @pytest.mark.asyncio
    async def test_fetch_returns_empty(self, fetcher):
        holdings = await fetcher.fetch_institutional_holdings("AAPL", limit=4)
        assert holdings == []

    @pytest.mark.asyncio
    async def test_close_is_noop(self, fetcher):
        await fetcher.close()  # Should not raise


# ------------------------------------------------------------------ #
#  Signal computation (unchanged — handles empty input)               #
# ------------------------------------------------------------------ #


class TestComputeInstitutionalSignals:
    def test_empty_holdings(self):
        signals = InstitutionalFetcher.compute_institutional_signals([])
        assert signals["institutional_ownership_pct"] == 0.0
        assert signals["institutional_holders_change"] == 0

    def test_with_two_periods(self):
        holdings = [
            {"institution_count": 120, "shares_change_pct": 5.0, "top10_concentration": 0.45},
            {"institution_count": 115, "shares_change_pct": 2.0, "top10_concentration": 0.42},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 5
        assert signals["institutional_shares_change"] == 5.0
        assert signals["institutional_concentration"] == 0.45

    def test_single_period(self):
        holdings = [
            {"institution_count": 100, "shares_change_pct": 0.0, "top10_concentration": 0.5},
        ]
        signals = InstitutionalFetcher.compute_institutional_signals(holdings)
        assert signals["institutional_holders_change"] == 0
