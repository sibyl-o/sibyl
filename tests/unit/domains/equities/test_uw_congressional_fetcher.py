"""Tests for UWCongressionalFetcher (House + Senate)."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.uw_congressional_fetcher import (
    UWCongressionalFetcher,
    _compute_filing_delay,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return UWCongressionalFetcher(client=mock_client)


# ------------------------------------------------------------------ #
#  _compute_filing_delay helper                                        #
# ------------------------------------------------------------------ #


class TestFilingDelay:
    def test_normal_delay(self):
        assert _compute_filing_delay("2026-03-01", "2026-03-15") == 14.0

    def test_same_day(self):
        assert _compute_filing_delay("2026-03-01", "2026-03-01") == 0.0

    def test_negative_clamped_to_zero(self):
        # Disclosure before transaction shouldn't happen but we handle it
        assert _compute_filing_delay("2026-03-15", "2026-03-01") == 0.0

    def test_empty_txn_date(self):
        assert _compute_filing_delay("", "2026-03-15") is None

    def test_empty_disc_date(self):
        assert _compute_filing_delay("2026-03-01", "") is None

    def test_both_empty(self):
        assert _compute_filing_delay("", "") is None

    def test_invalid_date(self):
        assert _compute_filing_delay("not-a-date", "2026-03-15") is None

    def test_iso_with_timezone(self):
        assert _compute_filing_delay("2026-03-01T00:00:00Z", "2026-03-15T00:00:00Z") == 14.0


# ------------------------------------------------------------------ #
#  fetch_trades                                                        #
# ------------------------------------------------------------------ #


class TestFetchTrades:
    @pytest.mark.asyncio
    async def test_parses_trades(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "ticker": "AAPL",
                    "politician": "Nancy Pelosi",
                    "chamber": "house",
                    "type": "purchase",
                    "amount": "$1,001 - $15,000",
                    "party": "D",
                    "transaction_date": "2026-03-01",
                    "disclosure_date": "2026-03-15",
                },
                {
                    "ticker": "MSFT",
                    "politician": "Dan Crenshaw",
                    "chamber": "house",
                    "type": "sale",
                    "amount": "$15,001 - $50,000",
                    "party": "R",
                    "transaction_date": "2026-03-05",
                    "disclosure_date": "2026-03-10",
                },
            ]
        }
        trades = await fetcher.fetch_trades()
        assert len(trades) == 2
        assert trades[0]["representative"] == "Nancy Pelosi"
        assert trades[0]["transaction_type"] == "buy"
        assert trades[0]["filing_delay_days"] == 14.0
        assert trades[1]["transaction_type"] == "sell"

    @pytest.mark.asyncio
    async def test_filters_by_ticker(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {"ticker": "AAPL", "type": "purchase", "transaction_date": "2026-03-01"},
                {"ticker": "MSFT", "type": "purchase", "transaction_date": "2026-03-01"},
                {"ticker": "AAPL", "type": "sale", "transaction_date": "2026-03-02"},
            ]
        }
        trades = await fetcher.fetch_trades("AAPL")
        assert len(trades) == 2
        assert all(t["ticker"] == "AAPL" for t in trades)

    @pytest.mark.asyncio
    async def test_normalizes_transaction_types(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {"ticker": "AAPL", "type": "purchase", "transaction_date": "2026-03-01"},
                {"ticker": "AAPL", "type": "P", "transaction_date": "2026-03-02"},
                {"ticker": "AAPL", "type": "sale_full", "transaction_date": "2026-03-03"},
                {"ticker": "AAPL", "txn_type": "buy", "transaction_date": "2026-03-04"},
            ]
        }
        trades = await fetcher.fetch_trades("AAPL")
        assert trades[0]["transaction_type"] == "buy"
        assert trades[1]["transaction_type"] == "buy"
        assert trades[2]["transaction_type"] == "sell"
        assert trades[3]["transaction_type"] == "buy"

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher, mock_client):
        mock_client.get.return_value = {}
        assert await fetcher.fetch_trades() == []

    @pytest.mark.asyncio
    async def test_empty_data_list(self, fetcher, mock_client):
        mock_client.get.return_value = {"data": []}
        assert await fetcher.fetch_trades() == []

    @pytest.mark.asyncio
    async def test_respects_limit(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {"ticker": "AAPL", "type": "purchase", "transaction_date": f"2026-03-0{i}"}
                for i in range(1, 6)
            ]
        }
        trades = await fetcher.fetch_trades(limit=3)
        assert len(trades) == 3

    @pytest.mark.asyncio
    async def test_senate_chamber(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "ticker": "AAPL",
                    "politician": "Mark Kelly",
                    "chamber": "senate",
                    "type": "purchase",
                    "party": "D",
                    "transaction_date": "2026-03-01",
                },
            ]
        }
        trades = await fetcher.fetch_trades("AAPL")
        assert trades[0]["chamber"] == "senate"


# ------------------------------------------------------------------ #
#  compute_congressional_signals                                       #
# ------------------------------------------------------------------ #


def _make_trade(txn_type, name, chamber="house", delay=None):
    return {
        "representative": name,
        "chamber": chamber,
        "transaction_type": txn_type,
        "filing_delay_days": delay,
    }


class TestComputeSignals:
    def test_empty_returns_all_nan(self):
        signals = UWCongressionalFetcher.compute_congressional_signals([])
        assert all(math.isnan(v) for v in signals.values())
        assert len(signals) == 4

    def test_feature_keys(self):
        signals = UWCongressionalFetcher.compute_congressional_signals([])
        expected = {
            "uw_congress_net_buys_90d",
            "uw_congress_buyer_count",
            "uw_congress_senate_buyer_count",
            "uw_congress_filing_delay_avg",
        }
        assert set(signals.keys()) == expected

    def test_net_buys_positive(self):
        trades = [
            _make_trade("buy", "Pelosi"),
            _make_trade("buy", "Crenshaw"),
            _make_trade("sell", "Tuberville"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_net_buys_90d"] == 1.0  # 2 buys - 1 sell

    def test_net_buys_negative(self):
        trades = [
            _make_trade("sell", "A"),
            _make_trade("sell", "B"),
            _make_trade("sell", "C"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_net_buys_90d"] == -3.0

    def test_buyer_count_distinct(self):
        trades = [
            _make_trade("buy", "Pelosi"),
            _make_trade("buy", "Pelosi"),  # same person, counted once
            _make_trade("buy", "Crenshaw"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_buyer_count"] == 2.0

    def test_senate_buyer_count(self):
        trades = [
            _make_trade("buy", "Kelly", chamber="senate"),
            _make_trade("buy", "Tuberville", chamber="senate"),
            _make_trade("buy", "Pelosi", chamber="house"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_buyer_count"] == 3.0
        assert signals["uw_congress_senate_buyer_count"] == 2.0

    def test_senate_buyer_zero_when_all_house(self):
        trades = [
            _make_trade("buy", "Pelosi", chamber="house"),
            _make_trade("buy", "Crenshaw", chamber="house"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_senate_buyer_count"] == 0.0

    def test_filing_delay_avg(self):
        trades = [
            _make_trade("buy", "A", delay=10),
            _make_trade("sell", "B", delay=20),
            _make_trade("buy", "C", delay=30),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_filing_delay_avg"] == pytest.approx(20.0)

    def test_filing_delay_nan_when_missing(self):
        trades = [
            _make_trade("buy", "A", delay=None),
            _make_trade("buy", "B", delay=None),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert math.isnan(signals["uw_congress_filing_delay_avg"])

    def test_filing_delay_skips_negative(self):
        trades = [
            _make_trade("buy", "A", delay=-5),
            _make_trade("buy", "B", delay=10),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_filing_delay_avg"] == pytest.approx(10.0)

    def test_bipartisan_scenario(self):
        trades = [
            _make_trade("buy", "Pelosi", chamber="house"),
            _make_trade("buy", "Kelly", chamber="senate"),
            _make_trade("buy", "Tuberville", chamber="senate"),
        ]
        signals = UWCongressionalFetcher.compute_congressional_signals(trades)
        assert signals["uw_congress_net_buys_90d"] == 3.0
        assert signals["uw_congress_buyer_count"] == 3.0
        assert signals["uw_congress_senate_buyer_count"] == 2.0


# ------------------------------------------------------------------ #
#  Extractor integration                                               #
# ------------------------------------------------------------------ #


class TestExtractorIntegration:
    def test_extract_with_congressional_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        signals = {
            "uw_congress_net_buys_90d": 5.0,
            "uw_congress_buyer_count": 3.0,
            "uw_congress_senate_buyer_count": 1.0,
            "uw_congress_filing_delay_avg": 12.5,
        }
        features = ext.extract(uw_congressional_signals=signals)
        assert features["uw_congress_net_buys_90d"] == 5.0
        assert features["uw_congress_senate_buyer_count"] == 1.0

    def test_extract_without_congressional_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        features = ext.extract()
        assert math.isnan(features["uw_congress_net_buys_90d"])
        assert math.isnan(features["uw_congress_filing_delay_avg"])

    def test_total_feature_count(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        # +2 Phase 2B lead-time; +2 IBS extension (ibs_smoothed, ibs_percentile)
        assert len(ext.feature_names()) == 327
