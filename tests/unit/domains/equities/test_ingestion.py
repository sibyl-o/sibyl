"""Tests for EquityIngestion orchestrator."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pandas as pd
import pytest

from sibyl.domains.equities.ingestion import (
    _FMP_GATED_ENDPOINTS,
    VALID_SOURCES,
    EquityIngestion,
)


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
        store=store,
        universe=universe,
        polygon_rate_delay=0,
        edgar_rate_delay=0,
        fmp_rate_delay=0,
        alpaca_rate_delay=0,
        cache_max_age=0,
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
        assert "price_targets" in VALID_SOURCES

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
        price_df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02"], utc=True),
                "open": [150.0, 151.0],
                "high": [155.0, 156.0],
                "low": [148.0, 149.0],
                "close": [153.0, 154.0],
                "volume": [1e6, 1.2e6],
                "vwap": [152.0, 153.5],
            }
        )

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
        """Test fundamentals ingestion via FMP fallback (no FINNHUB_API_KEY in test)."""
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_ratios = AsyncMock(
            return_value=[
                {"date": "2025-12-31", "priceToEarningsRatio": 25.0, "returnOnEquity": 0.3},
            ]
        )
        mock_fetcher.fetch_key_metrics = AsyncMock(
            return_value=[
                {"date": "2025-12-31", "evToEBITDA": 18.5},
            ]
        )
        mock_fetcher.fetch_profile = AsyncMock(return_value={"pe": 25.0})
        mock_fetcher.fetch_financial_growth = AsyncMock(return_value=[])
        ingestion._fundamental_fetcher = mock_fetcher

        # Without FINNHUB_API_KEY, falls back to FMP path
        counts = await ingestion._ingest_fundamentals(["AAPL"])
        assert counts["fundamentals"] > 0

    @pytest.mark.asyncio
    async def test_fmp_fundamentals_uses_annual_period(self, ingestion, store):
        """Regression: FMP /stable/ratios and /stable/key-metrics with
        period=quarter return 'Premium Query Parameter' on the current
        subscription (verified 2026-05-10), leaving ingest writing
        all-NaN rows. The v9_20260510 retrain pruned 370/542 features
        as a result, IR collapsed 1.056→0.734.

        This test pins ratios + key_metrics to period='annual' so a
        well-meaning revert ('quarterly is more granular') can't quietly
        re-break the trainer. /financial-growth still accepts quarter
        on the current tier — it's not pinned here.
        """
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_ratios = AsyncMock(return_value=[])
        mock_fetcher.fetch_key_metrics = AsyncMock(return_value=[])
        mock_fetcher.fetch_profile = AsyncMock(return_value={})
        mock_fetcher.fetch_financial_growth = AsyncMock(return_value=[])
        ingestion._fundamental_fetcher = mock_fetcher

        # Call the FMP path directly — the public `_ingest_fundamentals`
        # dispatches to Finnhub first when FINNHUB_API_KEY is set, which
        # would skip our spy. The FMP path is the regression target here.
        await ingestion._ingest_fundamentals_fmp(["AAPL"])

        # Lock in: ratios + key_metrics MUST use period='annual'
        ratios_kwargs = mock_fetcher.fetch_ratios.call_args.kwargs
        key_metrics_kwargs = mock_fetcher.fetch_key_metrics.call_args.kwargs
        assert ratios_kwargs.get("period") == "annual", (
            f"fetch_ratios period regressed to {ratios_kwargs.get('period')!r}; "
            "/stable/ratios?period=quarter is Premium-gated. See ingestion.py:649."
        )
        assert key_metrics_kwargs.get("period") == "annual", (
            f"fetch_key_metrics period regressed to {key_metrics_kwargs.get('period')!r}; "
            "/stable/key-metrics?period=quarter is Premium-gated. See ingestion.py:651."
        )

    @pytest.mark.asyncio
    async def test_fundamentals_cache_skips_fresh(self, ingestion, store):
        """Tickers with fresh cache should be skipped entirely."""
        # Save some fundamentals first to create a fresh file
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-12-31"], utc=True),
                "pe": [25.0],
            }
        )
        store.save_fundamentals("AAPL", df)

        # Set long cache max age so the file is considered fresh
        ingestion._cache_max_age = 86400

        mock_fetcher = AsyncMock()
        ingestion._fundamental_fetcher = mock_fetcher

        counts = await ingestion._ingest_fundamentals(["AAPL"])
        assert counts["fundamentals"] == 0
        # Fetcher should NOT have been called
        mock_fetcher.fetch_ratios.assert_not_awaited()


# ------------------------------------------------------------------ #
#  Earnings ingestion                                                  #
# ------------------------------------------------------------------ #


class TestEarningsIngestion:
    @pytest.mark.asyncio
    async def test_ingest_earnings(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_earnings_history = AsyncMock(
            return_value=[
                {
                    "date": "2025-10-30",
                    "eps_estimated": 1.5,
                    "eps_actual": 1.7,
                    "surprise_pct": 13.3,
                    "revenue_estimated": 1e10,
                    "revenue_actual": 1.05e10,
                },
            ]
        )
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
        mock_fetcher.fetch_recent_filings = AsyncMock(
            return_value=[
                {
                    "filing_date": "2025-11-01",
                    "form_type": "10-K",
                    "accession_number": "0001-23-456",
                    "primary_document_url": "https://example.com",
                },
            ]
        )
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
        mock_fetcher.fetch_insider_txns = AsyncMock(
            return_value=[
                {
                    "date": "2025-11-15",
                    "insider_name": "Tim Cook",
                    "title": "CEO",
                    "transaction_type": "sell",
                    "shares": 100_000,
                    "price": 190.0,
                    "value": 19_000_000,
                    "shares_owned_after": 500_000,
                },
            ]
        )
        ingestion._insider_fetcher = mock_fetcher

        counts = await ingestion._ingest_insider(["AAPL"])
        assert counts["insider"] > 0


# ------------------------------------------------------------------ #
#  Merge fundamentals helper                                           #
# ------------------------------------------------------------------ #


class TestMergeFundamentals:
    def test_merge_ratios_and_metrics(self):
        ratios = [
            {"date": "2025-12-31", "priceToEarningsRatio": 25.0, "returnOnEquity": 0.3},
        ]
        metrics = [
            {"date": "2025-12-31", "evToEBITDA": 18.5},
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

    def test_merge_with_growth_data(self):
        ratios = [
            {"date": "2025-12-31", "priceToEarningsRatio": 25.0},
        ]
        metrics = [{"date": "2025-12-31"}]
        growth = [
            {"date": "2025-12-31", "revenueGrowth": 0.08, "epsgrowth": 0.12},
        ]

        rows = EquityIngestion._merge_fundamentals(ratios, metrics, {}, growth=growth)
        assert len(rows) == 1
        assert rows[0]["revenue_growth_yoy"] == 0.08
        assert rows[0]["earnings_growth_yoy"] == 0.12

    def test_merge_expanded_ratios_fields(self):
        ratios = [
            {
                "date": "2025-12-31",
                "forwardPriceToEarningsGrowthRatio": 22.0,
                "forwardPE": 18.5,
                "revenuePerShare": 24.5,
                "bookValuePerShare": 4.0,
            },
        ]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {})
        assert rows[0]["peg_ratio"] == 22.0  # C14: was forward_pe (PEG)
        assert rows[0]["forward_pe"] == 18.5  # C14: now from correct forwardPE field
        assert rows[0]["revenue_per_share"] == 24.5
        assert rows[0]["book_value_per_share"] == 4.0

    def test_merge_expanded_key_metrics(self):
        metrics = [
            {
                "date": "2025-12-31",
                "returnOnInvestedCapital": 0.25,
                "freeCashFlowYield": 0.04,
            },
        ]
        rows = EquityIngestion._merge_fundamentals([], metrics, {})
        assert len(rows) == 1
        assert rows[0]["roic"] == 0.25
        assert rows[0]["fcf_yield"] == 0.04

    def test_margin_expansion_computed(self):
        ratios = [
            {"date": "2025-09-30", "operatingProfitMargin": 0.28},
            {"date": "2025-12-31", "operatingProfitMargin": 0.30},
        ]
        rows = EquityIngestion._merge_fundamentals(ratios, [], {})
        # Second period should have margin_expansion = 0.30 - 0.28 = 0.02
        by_date = {r["date"]: r for r in rows}
        assert abs(by_date["2025-12-31"].get("margin_expansion", 0) - 0.02) < 1e-10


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


# ------------------------------------------------------------------ #
#  Price target ingestion                                              #
# ------------------------------------------------------------------ #


class TestPriceTargetIngestion:
    @pytest.mark.asyncio
    async def test_ingest_price_targets(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_price_target_summary = AsyncMock(
            return_value={
                "lastQuarterAvgPriceTarget": 200.0,
                "lastYearHighEstimate": 250.0,
                "lastYearLowEstimate": 150.0,
                "lastQuarterCount": 15,
            }
        )
        ingestion._price_target_fetcher = mock_fetcher

        counts = await ingestion._ingest_price_targets(["AAPL"])
        assert counts["price_targets"] > 0
        assert store.has_data("AAPL", "price_targets")

    @pytest.mark.asyncio
    async def test_ingest_price_targets_empty(self, ingestion, store):
        mock_fetcher = AsyncMock()
        mock_fetcher.fetch_price_target_summary = AsyncMock(return_value={})
        ingestion._price_target_fetcher = mock_fetcher

        counts = await ingestion._ingest_price_targets(["AAPL"])
        assert counts["price_targets"] == 0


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


# ------------------------------------------------------------------ #
#  FMP gated endpoints                                                 #
# ------------------------------------------------------------------ #


class TestFmpGatedEndpoints:
    """Verify FMP gated endpoints configuration.

    The set was cleared for FMP Premium — all endpoints are now accessible.
    Tests verify the constant is a frozenset and that ingestion methods
    return valid counts (>= 0).
    """

    def test_gated_endpoints_is_frozenset(self):
        assert isinstance(_FMP_GATED_ENDPOINTS, frozenset)

    def test_financial_scores_is_not_gated(self):
        """A live probe (2026-08-01) showed /stable/financial-scores returns 200.

        It had been gated as a 402 endpoint, which suppressed a working, paid-for
        call and left the Piotroski/Altman quality inputs empty. Gating something
        that works looks identical downstream to something that returns nothing —
        both yield an absent feature and no error — so this asserts the specific
        entry rather than the whole set, and names the evidence that removed it.
        Re-add it only against a fresh probe showing a non-200.
        """
        assert "financial_scores" not in _FMP_GATED_ENDPOINTS

    @pytest.mark.asyncio
    async def test_estimates_returns_valid_count(self, ingestion):
        counts = await ingestion._ingest_estimates(["AAPL", "MSFT"])
        assert counts["estimates"] >= 0

    @pytest.mark.asyncio
    async def test_institutional_returns_valid_count(self, ingestion):
        counts = await ingestion._ingest_institutional(["AAPL", "MSFT"])
        assert counts["institutional"] >= 0

    @pytest.mark.asyncio
    async def test_short_interest_returns_valid_count(self, ingestion):
        counts = await ingestion._ingest_short_interest(["AAPL", "MSFT"])
        assert counts["short_interest"] >= 0

    @pytest.mark.asyncio
    async def test_financial_scores_returns_valid_count(self, ingestion):
        counts = await ingestion._ingest_financial_scores(["AAPL", "MSFT"])
        assert counts["financial_scores"] >= 0


# ------------------------------------------------------------------ #
#  Cache freshness                                                     #
# ------------------------------------------------------------------ #


class TestCacheFreshness:
    def test_is_fresh_no_data(self, ingestion):
        assert ingestion._is_fresh("ZZZZ", "prices") is False

    def test_is_fresh_with_data(self, ingestion, store):
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-12-31"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
                "vwap": [152.0],
            }
        )
        store.save_prices("AAPL", df)

        # With cache_max_age=0, file should NOT be fresh
        ingestion._cache_max_age = 0
        assert ingestion._is_fresh("AAPL", "prices") is False

        # With long cache age, file should be fresh
        ingestion._cache_max_age = 86400
        assert ingestion._is_fresh("AAPL", "prices") is True

    def test_is_fresh_unknown_type(self, ingestion):
        assert ingestion._is_fresh("AAPL", "unknown_type") is False

    @pytest.mark.asyncio
    async def test_prices_cache_skips_fresh(self, ingestion, store):
        """Tickers with fresh price cache should be skipped."""
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2025-12-31"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
                "vwap": [152.0],
            }
        )
        store.save_prices("AAPL", df)
        ingestion._cache_max_age = 86400

        mock_fetcher = AsyncMock()
        ingestion._price_fetcher = mock_fetcher

        counts = await ingestion._ingest_prices(["AAPL"], lookback_days=30)
        assert counts["prices"] == 0
        mock_fetcher.fetch_daily.assert_not_awaited()


# ------------------------------------------------------------------ #
#  Generic UW lane — per-lane freshness skip (#audit)                  #
# ------------------------------------------------------------------ #


class _FakeUWClient:
    has_key = True


def _make_uw_fetcher(calls: list[str]):
    class _Fetcher:
        def __init__(self, client=None):
            pass

        async def fetch(self, ticker):
            calls.append(ticker)
            return {"raw": 1}

    return _Fetcher


class TestGenericUWLaneFreshness:
    @pytest.mark.asyncio
    async def test_slow_lane_skips_fresh_ticker(self, ingestion, store, monkeypatch):
        """A 13F (quarterly) lane skips a ticker whose parquet is still fresh."""
        lane = "uw_inst_ownership"  # in _UW_LANE_TTL_S → 7-day TTL
        d = store._dir / lane
        d.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{"date": "2026-06-20", "x": 1.0}]).to_parquet(
            d / "AAPL.parquet", index=False
        )  # fresh on disk; MSFT has none

        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: _FakeUWClient())
        calls: list[str] = []
        res = await ingestion._ingest_generic_uw_ticker(
            lane, _make_uw_fetcher(calls), lambda raw: {"sig": 1.0}, ["AAPL", "MSFT"]
        )

        assert calls == ["MSFT"], "fresh AAPL must be served from cache, not refetched"
        assert res[lane] == 2, "both tickers counted as covered (1 cached + 1 fetched)"

    @pytest.mark.asyncio
    async def test_daily_lane_always_fetches(self, ingestion, store, monkeypatch):
        """A daily options lane (no TTL) refetches even with a fresh parquet."""
        lane = "uw_net_premium"  # NOT in _UW_LANE_TTL_S → always fetch
        d = store._dir / lane
        d.mkdir(parents=True, exist_ok=True)
        pd.DataFrame([{"date": "2026-06-20", "x": 1.0}]).to_parquet(d / "AAPL.parquet", index=False)

        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: _FakeUWClient())
        calls: list[str] = []
        await ingestion._ingest_generic_uw_ticker(
            lane, _make_uw_fetcher(calls), lambda raw: {"sig": 1.0}, ["AAPL"]
        )
        assert calls == ["AAPL"], "daily lane must refetch despite a fresh parquet"
