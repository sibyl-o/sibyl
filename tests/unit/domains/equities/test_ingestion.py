"""Tests for EquityIngestion orchestrator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.equities.ingestion import VALID_SOURCES, EquityIngestion


@pytest.fixture
def store(tmp_path):
    from sibyl.domains.equities.data.store import EquityDataStore
    return EquityDataStore(data_dir=str(tmp_path / "equities"))


@pytest.fixture
def universe():
    from sibyl.domains.equities.data.universe import EquityUniverse
    return EquityUniverse(tickers=["AAPL", "MSFT"])


@pytest.fixture
def ingestion(store, universe):
    return EquityIngestion(
        store=store, universe=universe,
        polygon_rate_delay=0, edgar_rate_delay=0, fmp_rate_delay=0,
    )


# ------------------------------------------------------------------ #
#  Source validation                                                   #
# ------------------------------------------------------------------ #


class TestSourceValidation:
    def test_valid_sources_constant(self):
        assert "all" in VALID_SOURCES
        assert "prices" in VALID_SOURCES
        assert "news" in VALID_SOURCES
        assert "congressional" in VALID_SOURCES

    @pytest.mark.asyncio
    async def test_invalid_source_raises(self, ingestion):
        with pytest.raises(ValueError, match="Unknown source"):
            await ingestion.ingest("bogus_source")


# ------------------------------------------------------------------ #
#  Price ingestion                                                     #
# ------------------------------------------------------------------ #


class TestPriceIngestion:
    @pytest.mark.asyncio
    async def test_ingest_prices_saves_to_store(self, ingestion, store):
        price_df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
            "open": [150.0, 151.0],
            "high": [155.0, 156.0],
            "low": [148.0, 149.0],
            "close": [153.0, 154.0],
            "volume": [1e6, 1.2e6],
            "vwap": [152.0, 153.5],
        })

        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_daily = AsyncMock(return_value=price_df)
        ingestion._price_fetcher = mock_fetcher

        counts = await ingestion._ingest_prices(["AAPL"], lookback_days=30)
        assert counts["prices"] > 0
        assert store.has_data("AAPL", "prices")

    @pytest.mark.asyncio
    async def test_ingest_prices_handles_failure(self, ingestion):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_daily = AsyncMock(side_effect=RuntimeError("API error"))
        ingestion._price_fetcher = mock_fetcher

        counts = await ingestion._ingest_prices(["AAPL"], lookback_days=30)
        assert counts["prices"] == 0


# ------------------------------------------------------------------ #
#  Fundamentals ingestion                                              #
# ------------------------------------------------------------------ #


class TestFundamentalsIngestion:
    @pytest.mark.asyncio
    async def test_ingest_fundamentals(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_ratios = AsyncMock(return_value=[
            {"date": "2025-12-31", "priceEarningsRatio": 25.0, "returnOnEquity": 0.3},
        ])
        mock_fetcher.fetch_key_metrics = AsyncMock(return_value=[
            {"date": "2025-12-31", "enterpriseValueOverEBITDA": 18.5},
        ])
        mock_fetcher.fetch_profile = AsyncMock(return_value={"pe": 25.0})
        ingestion._fundamental_fetcher = mock_fetcher

        counts = await ingestion._ingest_fundamentals(["AAPL"])
        assert counts["fundamentals"] > 0


# ------------------------------------------------------------------ #
#  Earnings ingestion                                                  #
# ------------------------------------------------------------------ #


class TestEarningsIngestion:
    @pytest.mark.asyncio
    async def test_ingest_earnings(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_earnings_history = AsyncMock(return_value=[
            {
                "date": "2025-10-30", "eps_estimated": 1.5,
                "eps_actual": 1.7, "surprise_pct": 13.3,
                "revenue_estimated": 1e10, "revenue_actual": 1.05e10,
            },
        ])
        ingestion._earnings_fetcher = mock_fetcher

        counts = await ingestion._ingest_earnings(["AAPL"])
        assert counts["earnings"] > 0


# ------------------------------------------------------------------ #
#  Filings ingestion                                                   #
# ------------------------------------------------------------------ #


class TestFilingsIngestion:
    @pytest.mark.asyncio
    async def test_ingest_filings(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_recent_filings = AsyncMock(return_value=[
            {
                "filing_date": "2025-11-01", "form_type": "10-K",
                "accession_number": "0001-23-456",
                "primary_document_url": "https://example.com",
            },
        ])
        ingestion._filing_fetcher = mock_fetcher

        counts = await ingestion._ingest_filings(["AAPL"])
        assert counts["filings"] > 0


# ------------------------------------------------------------------ #
#  Insider ingestion                                                   #
# ------------------------------------------------------------------ #


class TestInsiderIngestion:
    @pytest.mark.asyncio
    async def test_ingest_insider(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_insider_txns = AsyncMock(return_value=[
            {
                "date": "2025-11-15", "insider_name": "Tim Cook",
                "title": "CEO", "transaction_type": "sell",
                "shares": 100_000, "price": 190.0,
                "value": 19_000_000, "shares_owned_after": 500_000,
            },
        ])
        ingestion._insider_fetcher = mock_fetcher

        counts = await ingestion._ingest_insider(["AAPL"])
        assert counts["insider"] > 0


# ------------------------------------------------------------------ #
#  Merge fundamentals helper                                           #
# ------------------------------------------------------------------ #


class TestMergeFundamentals:
    def test_merge_ratios_and_metrics(self):
        ratios = [
            {"date": "2025-12-31", "priceEarningsRatio": 25.0, "returnOnEquity": 0.3},
        ]
        metrics = [
            {"date": "2025-12-31", "enterpriseValueOverEBITDA": 18.5},
        ]
        profile = {"pe": 24.0}

        rows = EquityIngestion._merge_fundamentals(ratios, metrics, profile)
        assert len(rows) == 1
        assert rows[0]["pe"] == 25.0  # From ratios, not profile (setdefault)
        assert rows[0]["ev_ebitda"] == 18.5

    def test_merge_empty(self):
        rows = EquityIngestion._merge_fundamentals([], [], {})
        assert rows == []

    def test_profile_fills_missing(self):
        ratios = [{"date": "2025-12-31"}]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {"pe": 30.0})
        assert rows[0]["pe"] == 30.0


# ------------------------------------------------------------------ #
#  EPS revision computation                                            #
# ------------------------------------------------------------------ #


class TestEPSRevision:
    def test_positive_revision(self):
        estimates = [
            {"estimatedEpsAvg": 2.0},
            {"estimatedEpsAvg": 1.8},
        ]
        result = EquityIngestion._compute_eps_revision(estimates, 0)
        assert result is not None
        assert abs(result - 11.11) < 0.1

    def test_no_previous(self):
        estimates = [{"estimatedEpsAvg": 2.0}]
        result = EquityIngestion._compute_eps_revision(estimates, 0)
        assert result is None


# ------------------------------------------------------------------ #
#  Close                                                               #
# ------------------------------------------------------------------ #


class TestClose:
    @pytest.mark.asyncio
    async def test_close_handles_none_fetchers(self, ingestion):
        await ingestion.close()

    @pytest.mark.asyncio
    async def test_close_calls_fetcher_close(self, ingestion):
        mock = AsyncMock()
        mock.close = AsyncMock()
        ingestion._price_fetcher = mock
        await ingestion.close()
        mock.close.assert_awaited_once()
