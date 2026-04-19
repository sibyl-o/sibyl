"""Tests for DarkPoolFetcher and Lee-Ready classification."""

from __future__ import annotations

import math
from unittest.mock import AsyncMock

import pytest

from sibyl.domains.equities.data.dark_pool_fetcher import (
    DarkPoolFetcher,
    _compute_daily_avg_sizes,
    _compute_daily_buy_ratios,
    _compute_daily_volumes,
    classify_lee_ready,
)


@pytest.fixture
def mock_client():
    client = AsyncMock()
    client.get = AsyncMock(return_value={})
    return client


@pytest.fixture
def fetcher(mock_client):
    return DarkPoolFetcher(client=mock_client)


# ------------------------------------------------------------------ #
#  Lee-Ready Classification                                            #
# ------------------------------------------------------------------ #


class TestClassifyLeeReady:
    def test_buy_above_midpoint(self):
        # midpoint = (100.00 + 100.20) / 2 = 100.10, price 100.15 > 100.10
        assert classify_lee_ready(100.15, 100.00, 100.20) == "buy"

    def test_sell_below_midpoint(self):
        # midpoint = 100.10, price 100.05 < 100.10
        assert classify_lee_ready(100.05, 100.00, 100.20) == "sell"

    def test_at_midpoint_is_unknown(self):
        # Exact midpoint = 100.10
        assert classify_lee_ready(100.10, 100.00, 100.20) == "unknown"

    def test_invalid_bid_zero(self):
        assert classify_lee_ready(50.0, 0, 50.10) == "unknown"

    def test_invalid_ask_zero(self):
        assert classify_lee_ready(50.0, 49.90, 0) == "unknown"

    def test_bid_equals_ask(self):
        assert classify_lee_ready(50.0, 50.0, 50.0) == "unknown"

    def test_bid_greater_than_ask(self):
        # Crossed market — should be unknown
        assert classify_lee_ready(50.0, 50.10, 49.90) == "unknown"

    def test_negative_values(self):
        assert classify_lee_ready(-1, -2, -0.5) == "unknown"

    def test_large_spread_buy(self):
        # Wide spread, midpoint=105, price 106 > 105
        assert classify_lee_ready(106.0, 100.0, 110.0) == "buy"

    def test_large_spread_sell(self):
        # Wide spread, midpoint=105, price 101 < 105
        assert classify_lee_ready(101.0, 100.0, 110.0) == "sell"


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetch:
    @pytest.mark.asyncio
    async def test_fetch_parses_prints(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "price": "150.55",
                    "volume": "5000",
                    "nbbo_bid": "150.40",
                    "nbbo_ask": "150.60",
                    "tracking_timestamp": "2026-04-01T14:30:00Z",
                },
                {
                    "price": "150.45",
                    "size": "3000",
                    "nbbo_bid": "150.40",
                    "nbbo_ask": "150.60",
                    "tracking_timestamp": "2026-04-01T14:31:00Z",
                },
            ]
        }

        prints = await fetcher.fetch("AAPL")
        assert len(prints) == 2
        assert prints[0]["price"] == 150.55
        assert prints[0]["size"] == 5000.0
        assert prints[0]["side"] == "buy"  # 150.55 > midpoint 150.50
        assert prints[1]["side"] == "sell"  # 150.45 < midpoint 150.50

    @pytest.mark.asyncio
    async def test_fetch_parses_prints_sides_correctly(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "price": "150.55",
                    "volume": "5000",
                    "nbbo_bid": "150.40",
                    "nbbo_ask": "150.60",
                    "tracking_timestamp": "2026-04-01T14:30:00Z",
                },
                {
                    "price": "150.42",
                    "size": "3000",
                    "nbbo_bid": "150.40",
                    "nbbo_ask": "150.60",
                    "tracking_timestamp": "2026-04-01T14:31:00Z",
                },
            ]
        }

        prints = await fetcher.fetch("AAPL")
        assert len(prints) == 2
        assert prints[0]["side"] == "buy"  # 150.55 > 150.50
        assert prints[1]["side"] == "sell"  # 150.42 < 150.50

    @pytest.mark.asyncio
    async def test_fetch_empty_response(self, fetcher, mock_client):
        mock_client.get.return_value = {}
        prints = await fetcher.fetch("AAPL")
        assert prints == []

    @pytest.mark.asyncio
    async def test_fetch_empty_data_list(self, fetcher, mock_client):
        mock_client.get.return_value = {"data": []}
        prints = await fetcher.fetch("AAPL")
        assert prints == []

    @pytest.mark.asyncio
    async def test_fetch_skips_invalid_prints(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {"price": "0", "volume": "5000", "nbbo_bid": "100", "nbbo_ask": "101"},
                {"price": "100", "volume": "0", "nbbo_bid": "99", "nbbo_ask": "101"},
                {"price": "100.50", "volume": "1000", "nbbo_bid": "100", "nbbo_ask": "101"},
            ]
        }
        prints = await fetcher.fetch("AAPL")
        assert len(prints) == 1  # only the valid print
        assert prints[0]["price"] == 100.50

    @pytest.mark.asyncio
    async def test_fetch_respects_limit(self, fetcher, mock_client):
        mock_client.get.return_value = {
            "data": [
                {
                    "price": "100",
                    "volume": "1000",
                    "nbbo_bid": "99",
                    "nbbo_ask": "101",
                    "tracking_timestamp": f"2026-04-0{i}T10:00:00Z",
                }
                for i in range(1, 6)
            ]
        }
        prints = await fetcher.fetch("AAPL", limit=3)
        assert len(prints) == 3

    @pytest.mark.asyncio
    async def test_fetch_normalizes_ticker_to_upper(self, fetcher, mock_client):
        mock_client.get.return_value = {"data": []}
        await fetcher.fetch("aapl")
        mock_client.get.assert_called_with("/darkpool/AAPL")

    @pytest.mark.asyncio
    async def test_fetch_handles_unexpected_format(self, fetcher, mock_client):
        mock_client.get.return_value = {"unexpected_key": "value"}
        prints = await fetcher.fetch("AAPL")
        assert prints == []

    @pytest.mark.asyncio
    async def test_fetch_handles_non_dict_response(self, fetcher, mock_client):
        mock_client.get.return_value = {"data": "not a list"}
        prints = await fetcher.fetch("AAPL")
        assert prints == []

    @pytest.mark.asyncio
    async def test_lazy_client_init_no_key_returns_empty(self, monkeypatch):
        # Clear env so the lazy-init client genuinely has no key. Without
        # this, a developer .env with UNUSUAL_WHALES_API_KEY would cause
        # the test to hit the real UW API and return live data.
        monkeypatch.delenv("UNUSUAL_WHALES_API_KEY", raising=False)
        fetcher = DarkPoolFetcher(client=None)
        # Lazy init creates a client without a key; get() returns {}
        # gracefully, so fetch() returns []
        result = await fetcher.fetch("AAPL")
        assert result == []


# ------------------------------------------------------------------ #
#  compute_dark_pool_signals                                           #
# ------------------------------------------------------------------ #


def _make_print(price, size, bid, ask, side=None, date="2026-04-01"):
    """Helper to create a normalized dark pool print dict."""
    if side is None:
        side = classify_lee_ready(price, bid, ask)
    return {
        "date": date,
        "price": price,
        "size": size,
        "nbbo_bid": bid,
        "nbbo_ask": ask,
        "side": side,
    }


class TestComputeSignals:
    def test_empty_prints_returns_all_nan(self):
        signals = DarkPoolFetcher.compute_dark_pool_signals([])
        assert all(math.isnan(v) for v in signals.values())
        assert len(signals) == 7

    def test_feature_keys(self):
        signals = DarkPoolFetcher.compute_dark_pool_signals([])
        expected_keys = {
            "dp_volume_pct",
            "dp_buy_volume_ratio",
            "dp_buy_volume_zscore",
            "dp_avg_trade_size_pctile",
            "dp_premium_discount",
            "dp_volume_zscore",
            "dp_block_ratio",
        }
        assert set(signals.keys()) == expected_keys

    def test_buy_volume_ratio_all_buys(self):
        prints = [
            _make_print(100.55, 1000, 100.0, 101.0),  # buy
            _make_print(100.60, 2000, 100.0, 101.0),  # buy
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_buy_volume_ratio"] == pytest.approx(1.0)

    def test_buy_volume_ratio_all_sells(self):
        prints = [
            _make_print(100.20, 1000, 100.0, 101.0),  # sell
            _make_print(100.10, 2000, 100.0, 101.0),  # sell
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_buy_volume_ratio"] == pytest.approx(0.0)

    def test_buy_volume_ratio_mixed(self):
        prints = [
            _make_print(100.60, 3000, 100.0, 101.0),  # buy (3000)
            _make_print(100.20, 1000, 100.0, 101.0),  # sell (1000)
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_buy_volume_ratio"] == pytest.approx(0.75)  # 3000/4000

    def test_volume_pct_with_avg_volume(self):
        prints = [
            _make_print(100.55, 100_000, 100.0, 101.0),
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=1_000_000)
        assert signals["dp_volume_pct"] == pytest.approx(0.1)  # 100K / 1M

    def test_volume_pct_nan_without_avg_volume(self):
        prints = [_make_print(100.55, 100_000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=0)
        assert math.isnan(signals["dp_volume_pct"])

    def test_block_ratio_no_blocks(self):
        prints = [
            _make_print(100.55, 5000, 100.0, 101.0),
            _make_print(100.55, 3000, 100.0, 101.0),
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_block_ratio"] == 0.0

    def test_block_ratio_all_blocks(self):
        prints = [
            _make_print(100.55, 15_000, 100.0, 101.0),
            _make_print(100.55, 20_000, 100.0, 101.0),
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_block_ratio"] == pytest.approx(1.0)

    def test_block_ratio_mixed(self):
        prints = [
            _make_print(100.55, 15_000, 100.0, 101.0),  # block
            _make_print(100.55, 5_000, 100.0, 101.0),  # not block
            _make_print(100.55, 3_000, 100.0, 101.0),  # not block
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert signals["dp_block_ratio"] == pytest.approx(1.0 / 3.0)

    def test_premium_discount_positive(self):
        # Price above midpoint → positive premium
        prints = [_make_print(100.60, 1000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        midpoint = 100.50
        expected = (100.60 - midpoint) / midpoint
        assert signals["dp_premium_discount"] == pytest.approx(expected)

    def test_premium_discount_negative(self):
        # Price below midpoint → negative (discount)
        prints = [_make_print(100.20, 1000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        midpoint = 100.50
        expected = (100.20 - midpoint) / midpoint
        assert signals["dp_premium_discount"] == pytest.approx(expected)

    def test_premium_discount_nan_no_nbbo(self):
        prints = [_make_print(100.20, 1000, 0, 0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert math.isnan(signals["dp_premium_discount"])

    def test_zscore_features_nan_without_history(self):
        prints = [_make_print(100.55, 1000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints)
        assert math.isnan(signals["dp_buy_volume_zscore"])
        assert math.isnan(signals["dp_volume_zscore"])
        assert math.isnan(signals["dp_avg_trade_size_pctile"])

    def test_zscore_features_with_history(self):
        # Create 30 days of history with varying volume per day
        import random

        rng = random.Random(42)
        history = []
        for day in range(1, 31):
            date_str = f"2026-03-{day:02d}"
            n_prints = rng.randint(5, 15)
            for _ in range(n_prints):
                size = rng.randint(500, 2000)
                history.append(_make_print(100.55, size, 100.0, 101.0, date=date_str))

        # Current prints with large volume (should be positive z-score)
        current = [
            _make_print(100.55, 50_000, 100.0, 101.0),
            _make_print(100.55, 50_000, 100.0, 101.0),
        ]

        signals = DarkPoolFetcher.compute_dark_pool_signals(
            current,
            avg_daily_volume=100_000,
            history=history,
        )
        # Volume zscore should be computable (not NaN)
        assert not math.isnan(signals["dp_volume_zscore"])
        # Elevated volume → positive z-score
        assert signals["dp_volume_zscore"] > 0

    def test_zscore_needs_minimum_history(self):
        # Only 5 days of history — not enough for z-score
        history = []
        for day in range(1, 6):
            history.append(_make_print(100.55, 1000, 100.0, 101.0, date=f"2026-03-{day:02d}"))

        current = [_make_print(100.55, 5000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(current, history=history)
        # Still NaN with only 5 history points (need 20+)
        assert math.isnan(signals["dp_volume_zscore"])

    def test_single_print(self):
        prints = [_make_print(100.55, 1000, 100.0, 101.0)]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=10_000)
        assert signals["dp_volume_pct"] == pytest.approx(0.1)
        assert signals["dp_block_ratio"] == 0.0
        # Single buy print
        assert signals["dp_buy_volume_ratio"] == pytest.approx(1.0)

    def test_zero_size_prints_ignored(self):
        prints = [
            _make_print(100.55, 0, 100.0, 101.0),
            _make_print(100.55, 1000, 100.0, 101.0),
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=10_000)
        assert signals["dp_volume_pct"] == pytest.approx(0.1)

    def test_all_unknown_side(self):
        # All prints at exact midpoint → unknown side
        prints = [
            _make_print(100.50, 1000, 100.0, 101.0),  # at midpoint
            _make_print(100.50, 2000, 100.0, 101.0),
        ]
        signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=30_000)
        # No directional volume → buy ratio is NaN (0/0)
        assert math.isnan(signals["dp_buy_volume_ratio"])


# ------------------------------------------------------------------ #
#  History aggregation helpers                                         #
# ------------------------------------------------------------------ #


class TestHistoryHelpers:
    def test_daily_buy_ratios(self):
        history = [
            _make_print(100.60, 3000, 100.0, 101.0, date="2026-04-01"),  # buy
            _make_print(100.20, 1000, 100.0, 101.0, date="2026-04-01"),  # sell
            _make_print(100.60, 5000, 100.0, 101.0, date="2026-04-02"),  # buy
        ]
        ratios = _compute_daily_buy_ratios(history)
        assert len(ratios) == 2
        assert ratios[0] == pytest.approx(0.75)  # 3000 / 4000
        assert ratios[1] == pytest.approx(1.0)  # 5000 / 5000

    def test_daily_buy_ratios_empty(self):
        assert _compute_daily_buy_ratios([]) == []

    def test_daily_volumes(self):
        history = [
            _make_print(100.0, 1000, 99.0, 101.0, date="2026-04-01"),
            _make_print(100.0, 2000, 99.0, 101.0, date="2026-04-01"),
            _make_print(100.0, 5000, 99.0, 101.0, date="2026-04-02"),
        ]
        volumes = _compute_daily_volumes(history)
        assert len(volumes) == 2
        assert volumes[0] == 3000.0  # day 1: 1000 + 2000
        assert volumes[1] == 5000.0  # day 2: 5000

    def test_daily_volumes_empty(self):
        assert _compute_daily_volumes([]) == []

    def test_daily_avg_sizes(self):
        history = [
            _make_print(100.0, 1000, 99.0, 101.0, date="2026-04-01"),
            _make_print(100.0, 3000, 99.0, 101.0, date="2026-04-01"),
            _make_print(100.0, 5000, 99.0, 101.0, date="2026-04-02"),
        ]
        avgs = _compute_daily_avg_sizes(history)
        assert len(avgs) == 2
        assert avgs[0] == pytest.approx(2000.0)  # mean(1000, 3000)
        assert avgs[1] == pytest.approx(5000.0)

    def test_daily_avg_sizes_empty(self):
        assert _compute_daily_avg_sizes([]) == []

    def test_daily_buy_ratios_skips_unknown(self):
        history = [
            _make_print(100.50, 1000, 100.0, 101.0, date="2026-04-01"),  # unknown (at midpoint)
            _make_print(100.60, 2000, 100.0, 101.0, date="2026-04-01"),  # buy
        ]
        ratios = _compute_daily_buy_ratios(history)
        # Only 2000 is directional (buy), unknown is excluded
        assert len(ratios) == 1
        assert ratios[0] == pytest.approx(1.0)  # 2000 buy / 2000 directional


# ------------------------------------------------------------------ #
#  Integration: extract() with dark pool signals                       #
# ------------------------------------------------------------------ #


class TestExtractorIntegration:
    def test_extract_with_dark_pool_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        signals = {
            "dp_volume_pct": 0.15,
            "dp_buy_volume_ratio": 0.72,
            "dp_buy_volume_zscore": 1.5,
            "dp_avg_trade_size_pctile": 0.85,
            "dp_premium_discount": 0.001,
            "dp_volume_zscore": 2.1,
            "dp_block_ratio": 0.25,
        }

        features = extractor.extract(dark_pool_signals=signals)
        assert features["dp_volume_pct"] == 0.15
        assert features["dp_buy_volume_ratio"] == 0.72
        assert features["dp_block_ratio"] == 0.25

    def test_extract_without_dark_pool_signals(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        features = extractor.extract()
        # All dp and uw features should be NaN
        assert math.isnan(features["dp_volume_pct"])
        assert math.isnan(features["dp_buy_volume_ratio"])
        assert math.isnan(features["dp_block_ratio"])
        assert math.isnan(features["uw_flow_sweep_pct"])
        assert math.isnan(features["uw_congress_net_buys_90d"])
        assert math.isnan(features["uw_market_tide"])

    def test_feature_count_includes_dark_pool(self):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        names = extractor.feature_names()
        dp_features = [n for n in names if n.startswith("dp_")]
        assert len(dp_features) == 7
        assert "dp_volume_pct" in dp_features
        assert "dp_block_ratio" in dp_features
