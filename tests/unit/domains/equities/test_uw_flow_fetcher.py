"""Tests for UWFlowFetcher (options flow + market tide)."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.uw_flow_fetcher import (
    UWFlowFetcher,
    _aggregate_daily_large_counts,
    _aggregate_daily_pc_ratios,
    _aggregate_daily_premiums,
    _safe_float,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return UWFlowFetcher(client=mock_client)


# ------------------------------------------------------------------ #
#  _safe_float helper                                                  #
# ------------------------------------------------------------------ #


class TestSafeFloat:
    def test_numeric_string(self):
        assert _safe_float("150.50") == 150.50

    def test_with_dollar_sign(self):
        assert _safe_float("$1,500,000") == 1500000.0

    def test_integer(self):
        assert _safe_float(42) == 42.0

    def test_none(self):
        assert _safe_float(None) == 0.0

    def test_empty_string(self):
        assert _safe_float("") == 0.0

    def test_garbage(self):
        assert _safe_float("N/A") == 0.0


# ------------------------------------------------------------------ #
#  fetch_ticker_flow                                                   #
# ------------------------------------------------------------------ #


class TestFetchTickerFlow:
    @pytest.mark.asyncio
    async def test_parses_flow_records(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "total_premium": "250000",
                    "put_call": "call",
                    "strike": "150",
                    "expiry": "2026-05-16",
                    "sentiment": "bullish",
                    "is_sweep": True,
                    "total_ask_side_prem": "200000",
                    "total_bid_side_prem": "50000",
                    "date": "2026-04-10T14:00:00Z",
                    "volume": "500",
                },
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL")
        assert len(flow) == 1
        assert flow[0]["premium"] == 250000.0
        assert flow[0]["option_type"] == "call"
        assert flow[0]["is_sweep"] is True
        assert flow[0]["is_bullish"] is True  # call with ask > bid = bullish

    @pytest.mark.asyncio
    async def test_put_selling_is_bullish(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "total_premium": "100000",
                    "put_call": "put",
                    "total_ask_side_prem": "30000",
                    "total_bid_side_prem": "70000",  # bid > ask for puts = bullish
                    "date": "2026-04-10",
                    "volume": "200",
                },
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL")
        assert flow[0]["is_bullish"] is True

    @pytest.mark.asyncio
    async def test_put_buying_is_bearish(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "total_premium": "100000",
                    "put_call": "put",
                    "total_ask_side_prem": "80000",
                    "total_bid_side_prem": "20000",  # ask > bid for puts = bearish
                    "date": "2026-04-10",
                    "volume": "200",
                },
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL")
        assert flow[0]["is_bullish"] is False

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher, mock_client):
        mock_client.get.return_value = {}
        assert await fetcher.fetch_ticker_flow("AAPL") == []

    @pytest.mark.asyncio
    async def test_skips_zero_premium(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {"total_premium": "0", "put_call": "call", "date": "2026-04-10"},
                {
                    "total_premium": "50000",
                    "put_call": "call",
                    "date": "2026-04-10",
                    "volume": "100",
                },
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL")
        assert len(flow) == 1
        assert flow[0]["premium"] == 50000.0

    @pytest.mark.asyncio
    async def test_normalizes_ticker(self, fetcher, mock_client):
        mock_client.get.return_value = {"data": []}
        await fetcher.fetch_ticker_flow("aapl")
        mock_client.get.assert_called_with("/stock/AAPL/flow-recent")

    @pytest.mark.asyncio
    async def test_respects_limit(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "total_premium": "10000",
                    "put_call": "call",
                    "date": f"2026-04-0{i}",
                    "volume": "100",
                }
                for i in range(1, 6)
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL", limit=3)
        assert len(flow) == 3

    @pytest.mark.asyncio
    async def test_sweep_detection_from_type_field(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "total_premium": "100000",
                    "type": "sweep",
                    "date": "2026-04-10",
                    "volume": "100",
                },
            ]
        }
        flow = await fetcher.fetch_ticker_flow("AAPL")
        assert flow[0]["is_sweep"] is True


# ------------------------------------------------------------------ #
#  fetch_market_tide                                                   #
# ------------------------------------------------------------------ #


class TestFetchMarketTide:
    @pytest.mark.asyncio
    async def test_parses_tide(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": {
                "net_premium": 500_000_000,
                "call_premium": 800_000_000,
                "put_premium": 300_000_000,
                "institutional_flow": 600_000_000,
                "retail_flow": 200_000_000,
            }
        }
        tide = await fetcher.fetch_market_tide()
        assert tide["call_premium"] == 800_000_000
        assert tide["put_premium"] == 300_000_000

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher, mock_client):
        mock_client.get.return_value = {}
        assert await fetcher.fetch_market_tide() == {}


# ------------------------------------------------------------------ #
#  compute_flow_signals                                                #
# ------------------------------------------------------------------ #


def _make_flow(premium, opt_type="call", is_sweep=False, is_bullish=True, date="2026-04-10"):
    return {
        "date": date,
        "premium": premium,
        "option_type": opt_type,
        "is_sweep": is_sweep,
        "is_bullish": is_bullish,
        "is_institutional": premium >= 50000,
    }


class TestComputeFlowSignals:
    def test_empty_returns_all_nan(self):
        signals = UWFlowFetcher.compute_flow_signals([])
        assert all(math.isnan(v) for v in signals.values())
        assert len(signals) == 7

    def test_feature_keys(self):
        signals = UWFlowFetcher.compute_flow_signals([])
        expected = {
            "uw_flow_premium_zscore",
            "uw_flow_call_put_premium_ratio",
            "uw_flow_sweep_pct",
            "uw_flow_bullish_pct",
            "uw_flow_large_trade_pctile",
            "uw_flow_put_call_oi_zscore",
            "uw_flow_institutional_ratio",
        }
        assert set(signals.keys()) == expected

    def test_sweep_pct(self):
        flow = [
            _make_flow(100_000, is_sweep=True),
            _make_flow(50_000, is_sweep=False),
            _make_flow(80_000, is_sweep=True),
        ]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert signals["uw_flow_sweep_pct"] == pytest.approx(2.0 / 3.0)

    def test_bullish_pct(self):
        flow = [
            _make_flow(100_000, is_bullish=True),
            _make_flow(50_000, is_bullish=False),
            _make_flow(80_000, is_bullish=True),
            _make_flow(60_000, is_bullish=True),
        ]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert signals["uw_flow_bullish_pct"] == pytest.approx(0.75)

    def test_institutional_ratio(self):
        flow = [
            _make_flow(100_000),  # institutional (>= 50K)
            _make_flow(10_000),  # not institutional
            _make_flow(200_000),  # institutional
        ]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert signals["uw_flow_institutional_ratio"] == pytest.approx(2.0 / 3.0)

    def test_call_put_ratio_all_calls(self):
        flow = [
            _make_flow(100_000, opt_type="call"),
            _make_flow(200_000, opt_type="call"),
        ]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert signals["uw_flow_call_put_premium_ratio"] == 10.0  # capped

    def test_call_put_ratio_mixed(self):
        flow = [
            _make_flow(200_000, opt_type="call"),
            _make_flow(100_000, opt_type="put"),
        ]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert signals["uw_flow_call_put_premium_ratio"] == pytest.approx(2.0)

    def test_zscore_nan_without_history(self):
        flow = [_make_flow(100_000)]
        signals = UWFlowFetcher.compute_flow_signals(flow)
        assert math.isnan(signals["uw_flow_premium_zscore"])
        assert math.isnan(signals["uw_flow_large_trade_pctile"])

    def test_zscore_with_history(self):
        import random

        rng = random.Random(42)
        history = []
        for day in range(1, 31):
            for _ in range(5):
                p = rng.randint(10_000, 80_000)
                history.append(_make_flow(p, date=f"2026-03-{day:02d}"))

        # Current with elevated premium
        current = [_make_flow(500_000)]
        signals = UWFlowFetcher.compute_flow_signals(current, history=history)
        assert not math.isnan(signals["uw_flow_premium_zscore"])
        assert signals["uw_flow_premium_zscore"] > 0  # elevated


# ------------------------------------------------------------------ #
#  compute_market_tide_signals                                         #
# ------------------------------------------------------------------ #


class TestComputeMarketTideSignals:
    def test_empty_returns_all_nan(self):
        signals = UWFlowFetcher.compute_market_tide_signals({})
        assert all(math.isnan(v) for v in signals.values())
        assert len(signals) == 4

    def test_feature_keys(self):
        signals = UWFlowFetcher.compute_market_tide_signals({})
        expected = {
            "uw_market_tide",
            "uw_market_tide_zscore",
            "uw_sector_flow_rank",
            "uw_institutional_retail_ratio",
        }
        assert set(signals.keys()) == expected

    def test_tide_from_premiums(self):
        tide = {"call_premium": 800, "put_premium": 200}
        signals = UWFlowFetcher.compute_market_tide_signals(tide)
        # (800 - 200) / (800 + 200) = 0.6
        assert signals["uw_market_tide"] == pytest.approx(0.6)

    def test_tide_bearish(self):
        tide = {"call_premium": 200, "put_premium": 800}
        signals = UWFlowFetcher.compute_market_tide_signals(tide)
        assert signals["uw_market_tide"] == pytest.approx(-0.6)

    def test_institutional_retail_ratio(self):
        tide = {"institutional_flow": 600, "retail_flow": 200, "call_premium": 0, "put_premium": 0}
        signals = UWFlowFetcher.compute_market_tide_signals(tide)
        assert signals["uw_institutional_retail_ratio"] == pytest.approx(3.0)

    def test_institutional_retail_ratio_zero_retail(self):
        tide = {"institutional_flow": 600, "retail_flow": 0, "call_premium": 0, "put_premium": 0}
        signals = UWFlowFetcher.compute_market_tide_signals(tide)
        assert signals["uw_institutional_retail_ratio"] == 10.0  # capped

    def test_sector_flow_rank(self):
        sector_flows = {
            "Technology": 100,
            "Healthcare": 50,
            "Energy": 200,
            "Financials": 150,
        }
        signals = UWFlowFetcher.compute_market_tide_signals(
            {"call_premium": 0, "put_premium": 0},
            sector="Healthcare",
            sector_flows=sector_flows,
        )
        # Healthcare=50, sorted: [50,100,150,200], rank=1/4=0.25
        assert signals["uw_sector_flow_rank"] == pytest.approx(0.25)

    def test_sector_flow_rank_top(self):
        sector_flows = {"Technology": 100, "Energy": 200}
        signals = UWFlowFetcher.compute_market_tide_signals(
            {"call_premium": 0, "put_premium": 0},
            sector="Energy",
            sector_flows=sector_flows,
        )
        assert signals["uw_sector_flow_rank"] == pytest.approx(1.0)

    def test_zscore_with_history(self):
        import random

        rng = random.Random(42)
        # 25 days of history with varying tide (need nonzero std)
        history = [
            {"call_premium": rng.randint(400, 600), "put_premium": rng.randint(400, 600)}
            for _ in range(25)
        ]
        # Current is very bullish
        tide = {"call_premium": 950, "put_premium": 50}
        signals = UWFlowFetcher.compute_market_tide_signals(tide, history=history)
        assert not math.isnan(signals["uw_market_tide_zscore"])
        assert signals["uw_market_tide_zscore"] > 0

    def test_zscore_nan_insufficient_history(self):
        history = [{"call_premium": 500, "put_premium": 500} for _ in range(5)]
        tide = {"call_premium": 900, "put_premium": 100}
        signals = UWFlowFetcher.compute_market_tide_signals(tide, history=history)
        assert math.isnan(signals["uw_market_tide_zscore"])


# ------------------------------------------------------------------ #
#  History aggregation helpers                                         #
# ------------------------------------------------------------------ #


class TestAggregationHelpers:
    def test_daily_premiums(self):
        records = [
            _make_flow(100_000, date="2026-04-01"),
            _make_flow(200_000, date="2026-04-01"),
            _make_flow(50_000, date="2026-04-02"),
        ]
        premiums = _aggregate_daily_premiums(records)
        assert len(premiums) == 2
        assert premiums[0] == 300_000  # day 1
        assert premiums[1] == 50_000  # day 2

    def test_daily_premiums_empty(self):
        assert _aggregate_daily_premiums([]) == []

    def test_daily_large_counts(self):
        records = [
            _make_flow(200_000, date="2026-04-01"),  # large
            _make_flow(50_000, date="2026-04-01"),  # not large
            _make_flow(150_000, date="2026-04-02"),  # large
        ]
        counts = _aggregate_daily_large_counts(records)
        assert len(counts) == 2
        assert counts[0] == 1  # day 1: one large trade
        assert counts[1] == 1  # day 2: one large trade

    def test_daily_pc_ratios(self):
        records = [
            _make_flow(200_000, opt_type="call", date="2026-04-01"),
            _make_flow(100_000, opt_type="put", date="2026-04-01"),
        ]
        ratios = _aggregate_daily_pc_ratios(records)
        assert len(ratios) == 1
        assert ratios[0] == pytest.approx(0.5)  # put/call = 100K/200K


# ------------------------------------------------------------------ #
#  Extractor integration                                               #
# ------------------------------------------------------------------ #


class TestExtractorIntegration:
    def test_extract_with_flow_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        signals = {
            "uw_flow_premium_zscore": 2.5,
            "uw_flow_sweep_pct": 0.4,
            "uw_flow_bullish_pct": 0.65,
        }
        features = ext.extract(uw_flow_signals=signals)
        assert features["uw_flow_premium_zscore"] == 2.5
        assert features["uw_flow_sweep_pct"] == 0.4
        assert math.isnan(features["uw_flow_institutional_ratio"])  # not provided

    def test_extract_with_tide_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        signals = {"uw_market_tide": 0.3, "uw_institutional_retail_ratio": 2.5}
        features = ext.extract(uw_market_tide_signals=signals)
        assert features["uw_market_tide"] == 0.3
        assert features["uw_institutional_retail_ratio"] == 2.5
