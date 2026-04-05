"""Tests for Phase 1: Data Foundation — CoinMetrics, CryptoQuant fetchers,
network health and exchange flow features, and store integration.

Coverage:
    - CoinMetricsFetcher: HTTP mocking, parsing, error handling (~15 tests)
    - CryptoQuantFetcher: HTTP mocking, parsing, error handling (~15 tests)
    - CryptoDataStore: coinmetrics + exchange_flow save/load (~8 tests)
    - Network health features: extraction logic (~8 tests)
    - Exchange flow features: extraction logic (~8 tests)
    - Feature integration: count, supplementary set (~4 tests)
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.data.coinmetrics_fetcher import (
    COINMETRICS_METRICS,
    DEFAULT_ASSETS,
    CoinMetricsFetcher,
)
from sibyl.domains.crypto.data.cryptoquant_fetcher import (
    EXCHANGE_FLOW_METRICS,
    CryptoQuantFetcher,
)
from sibyl.domains.crypto.data.schema import CoinMetricsPoint, ExchangeFlowPoint
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

# ── Fixtures ──────────────────────────────────────────────


@pytest.fixture
def coinmetrics_fetcher():
    return CoinMetricsFetcher(api_key="test-key")


@pytest.fixture
def cryptoquant_fetcher():
    return CryptoQuantFetcher(api_key="test-key")


@pytest.fixture
def store(tmp_path):
    return CryptoDataStore(data_dir=tmp_path / "crypto")


@pytest.fixture
def extractor():
    return CryptoFeatureExtractor()


def _make_prices(n: int = 100, start: datetime | None = None) -> pd.DataFrame:
    """Generate a minimal OHLCV DataFrame for feature extraction."""
    if start is None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
    rng = np.random.default_rng(42)
    timestamps = [start + timedelta(hours=i) for i in range(n)]
    close = 50000 + np.cumsum(rng.standard_normal(n) * 100)
    return pd.DataFrame(
        {
            "timestamp": timestamps,
            "open": close - rng.uniform(50, 200, n),
            "high": close + rng.uniform(0, 300, n),
            "low": close - rng.uniform(0, 300, n),
            "close": close,
            "volume": rng.uniform(100, 1000, n),
        }
    )


def _make_coinmetrics_df(
    metric: str,
    n: int = 40,
    start: datetime | None = None,
) -> pd.DataFrame:
    """Generate a mock Coin Metrics DataFrame."""
    if start is None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
    rng = np.random.default_rng(42)
    timestamps = [start + timedelta(days=i) for i in range(n)]
    values = rng.uniform(0.5, 5.0, n)
    return pd.DataFrame({"timestamp": timestamps, "value": values})


def _make_exchange_flow_df(
    metric: str,
    n: int = 40,
    start: datetime | None = None,
) -> pd.DataFrame:
    """Generate a mock exchange flow DataFrame."""
    if start is None:
        start = datetime(2024, 1, 1, tzinfo=UTC)
    rng = np.random.default_rng(42)
    timestamps = [start + timedelta(days=i) for i in range(n)]
    values = rng.uniform(100, 10000, n)
    return pd.DataFrame({"timestamp": timestamps, "value": values})


# ══════════════════════════════════════════════════════════
# CoinMetricsFetcher
# ══════════════════════════════════════════════════════════


class TestCoinMetricsFetcherInit:
    def test_default_no_key(self):
        f = CoinMetricsFetcher()
        assert f._api_key == ""

    def test_explicit_key(self):
        f = CoinMetricsFetcher(api_key="my-key")
        assert f._api_key == "my-key"

    def test_metrics_catalogue(self):
        assert "AdrActCnt" in COINMETRICS_METRICS
        assert "NVTAdj" in COINMETRICS_METRICS
        assert "CapMVRVCur" in COINMETRICS_METRICS
        assert "CapRealUSD" in COINMETRICS_METRICS
        assert "SplyActPct" in COINMETRICS_METRICS

    def test_default_assets(self):
        assert "btc" in DEFAULT_ASSETS
        assert "eth" in DEFAULT_ASSETS


class TestCoinMetricsFetchMetric:
    @pytest.mark.asyncio
    async def test_parses_response(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"time": "2024-01-01T00:00:00.000000000Z", "AdrActCnt": "850000"},
                {"time": "2024-01-02T00:00:00.000000000Z", "AdrActCnt": "920000"},
            ],
        }
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await coinmetrics_fetcher.fetch_metric("AdrActCnt", "btc")
        assert len(points) == 2
        assert isinstance(points[0], CoinMetricsPoint)
        assert points[0].value == 850000.0
        assert points[1].value == 920000.0
        assert points[0].timestamp < points[1].timestamp
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_skips_null_values(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"time": "2024-01-01T00:00:00.000000000Z", "NVTAdj": "50.5"},
                {"time": "2024-01-02T00:00:00.000000000Z", "NVTAdj": None},
                {"time": "2024-01-03T00:00:00.000000000Z", "NVTAdj": "48.2"},
            ],
        }
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await coinmetrics_fetcher.fetch_metric("NVTAdj", "btc")
        assert len(points) == 2
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_http_error_returns_empty(self, coinmetrics_fetcher):
        import httpx

        coinmetrics_fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("connection refused"),
        )
        points = await coinmetrics_fetcher.fetch_metric("AdrActCnt", "btc")
        assert points == []
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_malformed_entry_skipped(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"time": "2024-01-01T00:00:00.000000000Z", "AdrActCnt": "valid"},
                {"bad_key": "no_time"},  # malformed
                {"time": "2024-01-02T00:00:00.000000000Z", "AdrActCnt": "200"},
            ],
        }
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await coinmetrics_fetcher.fetch_metric("AdrActCnt", "btc")
        # First entry fails (value "valid" can't be float), second is malformed, third OK
        assert len(points) == 1
        assert points[0].value == 200.0
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_empty_data_returns_empty(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": []}
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await coinmetrics_fetcher.fetch_metric("AdrActCnt", "btc")
        assert points == []
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_sorted_by_timestamp(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"time": "2024-01-03T00:00:00.000000000Z", "AdrActCnt": "300"},
                {"time": "2024-01-01T00:00:00.000000000Z", "AdrActCnt": "100"},
                {"time": "2024-01-02T00:00:00.000000000Z", "AdrActCnt": "200"},
            ],
        }
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await coinmetrics_fetcher.fetch_metric("AdrActCnt", "btc")
        assert [p.value for p in points] == [100.0, 200.0, 300.0]
        await coinmetrics_fetcher.close()


class TestCoinMetricsFetchAll:
    @pytest.mark.asyncio
    async def test_fetch_all_structure(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": []}
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await coinmetrics_fetcher.fetch_all(assets=["btc"])
        assert "btc" in result
        for metric in COINMETRICS_METRICS:
            assert metric in result["btc"]
        await coinmetrics_fetcher.close()

    @pytest.mark.asyncio
    async def test_fetch_all_multi_asset(self, coinmetrics_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"data": []}
        mock_resp.raise_for_status = MagicMock()
        coinmetrics_fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await coinmetrics_fetcher.fetch_all(assets=["btc", "eth"])
        assert "btc" in result
        assert "eth" in result
        await coinmetrics_fetcher.close()


# ══════════════════════════════════════════════════════════
# CryptoQuantFetcher
# ══════════════════════════════════════════════════════════


class TestCryptoQuantFetcherInit:
    def test_default_no_key(self):
        f = CryptoQuantFetcher()
        assert f._api_key == ""

    def test_explicit_key(self):
        f = CryptoQuantFetcher(api_key="cq-key")
        assert f._api_key == "cq-key"

    def test_metrics_catalogue(self):
        assert "exchange_reserve" in EXCHANGE_FLOW_METRICS
        assert "exchange_inflow" in EXCHANGE_FLOW_METRICS
        assert "exchange_outflow" in EXCHANGE_FLOW_METRICS
        assert "exchange_netflow" in EXCHANGE_FLOW_METRICS
        assert "miner_outflow" in EXCHANGE_FLOW_METRICS


class TestCryptoQuantFetchMetric:
    @pytest.mark.asyncio
    async def test_parses_iso_response(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": {"code": 200},
            "result": {
                "data": [
                    {"date": "2024-01-01T00:00:00Z", "value": 2350000.5},
                    {"date": "2024-01-02T00:00:00Z", "value": 2340000.2},
                ],
            },
        }
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await cryptoquant_fetcher.fetch_metric("exchange_reserve", "btc")
        assert len(points) == 2
        assert isinstance(points[0], ExchangeFlowPoint)
        assert points[0].value == pytest.approx(2350000.5)
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_parses_epoch_ms_response(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "data": [
                    {"datetime": 1704067200000, "value": 5000.0},  # epoch ms
                ],
            },
        }
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await cryptoquant_fetcher.fetch_metric("exchange_inflow", "btc")
        assert len(points) == 1
        assert points[0].value == 5000.0
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_unknown_metric_returns_empty(self, cryptoquant_fetcher):
        points = await cryptoquant_fetcher.fetch_metric("unknown_metric", "btc")
        assert points == []
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_http_error_returns_empty(self, cryptoquant_fetcher):
        import httpx

        cryptoquant_fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timed out"),
        )
        points = await cryptoquant_fetcher.fetch_metric("exchange_reserve", "btc")
        assert points == []
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_skips_null_values(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "data": [
                    {"date": "2024-01-01T00:00:00Z", "value": 100.0},
                    {"date": "2024-01-02T00:00:00Z", "value": None},
                    {"date": "2024-01-03T00:00:00Z", "value": 300.0},
                ],
            },
        }
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await cryptoquant_fetcher.fetch_metric("exchange_reserve", "btc")
        assert len(points) == 2
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_sorted_by_timestamp(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "result": {
                "data": [
                    {"date": "2024-01-03T00:00:00Z", "value": 300},
                    {"date": "2024-01-01T00:00:00Z", "value": 100},
                ],
            },
        }
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        points = await cryptoquant_fetcher.fetch_metric("exchange_reserve", "btc")
        assert points[0].value == 100.0
        assert points[1].value == 300.0
        await cryptoquant_fetcher.close()


class TestCryptoQuantFetchAll:
    @pytest.mark.asyncio
    async def test_fetch_all_structure(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"result": {"data": []}}
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await cryptoquant_fetcher.fetch_all(assets=["btc"])
        assert "btc" in result
        # miner_outflow should be included for BTC
        assert "miner_outflow" in result["btc"]
        await cryptoquant_fetcher.close()

    @pytest.mark.asyncio
    async def test_miner_outflow_skipped_for_eth(self, cryptoquant_fetcher):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"result": {"data": []}}
        mock_resp.raise_for_status = MagicMock()
        cryptoquant_fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await cryptoquant_fetcher.fetch_all(assets=["eth"])
        assert "miner_outflow" not in result["eth"]
        await cryptoquant_fetcher.close()


# ══════════════════════════════════════════════════════════
# CryptoDataStore — CoinMetrics + Exchange Flows
# ══════════════════════════════════════════════════════════


class TestCoinMetricsStorage:
    def test_save_and_load(self, store):
        points = [
            CoinMetricsPoint(datetime(2024, 1, 1, tzinfo=UTC), 850000.0),
            CoinMetricsPoint(datetime(2024, 1, 2, tzinfo=UTC), 920000.0),
        ]
        count = store.save_coinmetrics("btc", "AdrActCnt", points)
        assert count == 2

        df = store.load_coinmetrics("btc", "AdrActCnt")
        assert len(df) == 2
        assert list(df.columns) == ["timestamp", "value"]
        assert df.iloc[0]["value"] == pytest.approx(850000.0)

    def test_save_empty_returns_zero(self, store):
        assert store.save_coinmetrics("btc", "AdrActCnt", []) == 0

    def test_load_missing_returns_empty(self, store):
        df = store.load_coinmetrics("btc", "AdrActCnt")
        assert df.empty

    def test_merge_deduplicates(self, store):
        p1 = [
            CoinMetricsPoint(datetime(2024, 1, 1, tzinfo=UTC), 100.0),
            CoinMetricsPoint(datetime(2024, 1, 2, tzinfo=UTC), 200.0),
        ]
        store.save_coinmetrics("btc", "NVTAdj", p1)

        p2 = [
            CoinMetricsPoint(datetime(2024, 1, 2, tzinfo=UTC), 250.0),  # updated
            CoinMetricsPoint(datetime(2024, 1, 3, tzinfo=UTC), 300.0),
        ]
        count = store.save_coinmetrics("btc", "NVTAdj", p2)
        assert count == 3

        df = store.load_coinmetrics("btc", "NVTAdj")
        jan2 = df[df["timestamp"].dt.day == 2].iloc[0]
        assert jan2["value"] == pytest.approx(250.0)  # last wins


class TestExchangeFlowStorage:
    def test_save_and_load(self, store):
        points = [
            ExchangeFlowPoint(datetime(2024, 1, 1, tzinfo=UTC), 2350000.0),
            ExchangeFlowPoint(datetime(2024, 1, 2, tzinfo=UTC), 2340000.0),
        ]
        count = store.save_exchange_flow("btc", "exchange_reserve", points)
        assert count == 2

        df = store.load_exchange_flow("btc", "exchange_reserve")
        assert len(df) == 2
        assert list(df.columns) == ["timestamp", "value"]

    def test_save_empty_returns_zero(self, store):
        assert store.save_exchange_flow("btc", "exchange_inflow", []) == 0

    def test_load_missing_returns_empty(self, store):
        df = store.load_exchange_flow("btc", "exchange_inflow")
        assert df.empty

    def test_path_includes_asset_and_metric(self, store):
        path = store._exchange_flow_path("btc", "exchange_reserve")
        assert "exchange_flow_btc_exchange_reserve" in path.name


# ══════════════════════════════════════════════════════════
# Schema dataclasses
# ══════════════════════════════════════════════════════════


class TestSchemaDataclasses:
    def test_coinmetrics_point_frozen(self):
        pt = CoinMetricsPoint(datetime(2024, 1, 1, tzinfo=UTC), 42.0)
        with pytest.raises(AttributeError):
            pt.value = 99.0  # type: ignore[misc]

    def test_exchange_flow_point_frozen(self):
        pt = ExchangeFlowPoint(datetime(2024, 1, 1, tzinfo=UTC), 5000.0)
        with pytest.raises(AttributeError):
            pt.value = 99.0  # type: ignore[misc]

    def test_coinmetrics_point_fields(self):
        ts = datetime(2024, 6, 15, tzinfo=UTC)
        pt = CoinMetricsPoint(timestamp=ts, value=123.45)
        assert pt.timestamp == ts
        assert pt.value == 123.45

    def test_exchange_flow_point_fields(self):
        ts = datetime(2024, 6, 15, tzinfo=UTC)
        pt = ExchangeFlowPoint(timestamp=ts, value=9876.5)
        assert pt.timestamp == ts
        assert pt.value == 9876.5


# ══════════════════════════════════════════════════════════
# Network Health Features
# ══════════════════════════════════════════════════════════


class TestNetworkHealthFeatures:
    def test_none_data_returns_nan(self, extractor):
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert math.isnan(features["nvt_ratio"])
        assert math.isnan(features["mvrv_zscore"])
        assert math.isnan(features["active_addresses_change_7d"])
        assert math.isnan(features["realized_cap_change_30d"])
        assert math.isnan(features["supply_active_pct"])

    def test_with_coinmetrics_data(self, extractor):
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        cm_data = {
            "NVTAdj": _make_coinmetrics_df("NVTAdj"),
            "CapMVRVCur": _make_coinmetrics_df("CapMVRVCur"),
            "AdrActCnt": _make_coinmetrics_df("AdrActCnt"),
            "CapRealUSD": _make_coinmetrics_df("CapRealUSD"),
            "SplyActPct": _make_coinmetrics_df("SplyActPct"),
        }
        features = extractor.extract(prices, meta, as_of, coinmetrics_data=cm_data)

        # With data provided, features should NOT be NaN
        assert not math.isnan(features["nvt_ratio"])
        assert not math.isnan(features["mvrv_zscore"])
        assert not math.isnan(features["supply_active_pct"])

    def test_pct_change_needs_lookback(self, extractor):
        """active_addresses_change_7d needs >= 8 data points."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        # Only 3 data points — not enough for 7-day lookback
        start = datetime(2024, 1, 1, tzinfo=UTC)
        short_df = pd.DataFrame(
            {
                "timestamp": [start + timedelta(days=i) for i in range(3)],
                "value": [100.0, 110.0, 120.0],
            }
        )
        cm_data = {"AdrActCnt": short_df, "NVTAdj": short_df}
        features = extractor.extract(prices, meta, as_of, coinmetrics_data=cm_data)

        # NVT should work (latest value), but 7d change should be NaN
        assert not math.isnan(features["nvt_ratio"])
        assert math.isnan(features["active_addresses_change_7d"])

    def test_point_in_time_filter(self, extractor):
        """Features should only use data <= as_of (no look-ahead)."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")

        start = datetime(2024, 1, 1, tzinfo=UTC)
        cm_df = pd.DataFrame(
            {
                "timestamp": [start + timedelta(days=i) for i in range(10)],
                "value": [float(i + 1) for i in range(10)],
            }
        )
        cm_data = {"NVTAdj": cm_df}

        # Extract at day 5 — should see value=5 (day index 4, value=5.0)
        as_of_early = datetime(2024, 1, 5, 12, tzinfo=UTC)
        features_early = extractor.extract(
            prices,
            meta,
            as_of_early,
            coinmetrics_data=cm_data,
        )

        # Extract at day 10 — should see value=10
        as_of_late = datetime(2024, 1, 10, 12, tzinfo=UTC)
        features_late = extractor.extract(
            prices,
            meta,
            as_of_late,
            coinmetrics_data=cm_data,
        )

        assert features_early["nvt_ratio"] == pytest.approx(5.0)
        assert features_late["nvt_ratio"] == pytest.approx(10.0)

    def test_empty_metric_df_returns_nan(self, extractor):
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        cm_data = {"NVTAdj": pd.DataFrame(columns=["timestamp", "value"])}
        features = extractor.extract(prices, meta, as_of, coinmetrics_data=cm_data)
        assert math.isnan(features["nvt_ratio"])


# ══════════════════════════════════════════════════════════
# Exchange Flow Features
# ══════════════════════════════════════════════════════════


class TestExchangeFlowFeatures:
    def test_none_data_returns_nan(self, extractor):
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)
        features = extractor.extract(prices, meta, as_of)

        assert math.isnan(features["exchange_reserve_change_pct"])
        assert math.isnan(features["exchange_netflow_ratio"])
        assert math.isnan(features["exchange_inflow_zscore_7d"])
        assert math.isnan(features["miner_outflow_zscore_7d"])
        assert math.isnan(features["exchange_whale_ratio"])

    def test_with_exchange_flow_data(self, extractor):
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        ef_data = {
            "exchange_reserve": _make_exchange_flow_df("exchange_reserve"),
            "exchange_inflow": _make_exchange_flow_df("exchange_inflow"),
            "exchange_outflow": _make_exchange_flow_df("exchange_outflow"),
            "exchange_netflow": _make_exchange_flow_df("exchange_netflow"),
            "miner_outflow": _make_exchange_flow_df("miner_outflow"),
        }
        features = extractor.extract(
            prices,
            meta,
            as_of,
            exchange_flow_data=ef_data,
        )

        # Whale ratio and netflow ratio should be populated
        assert not math.isnan(features["exchange_whale_ratio"])
        assert not math.isnan(features["exchange_netflow_ratio"])

    def test_whale_ratio_bounded(self, extractor):
        """exchange_whale_ratio = inflow / (inflow + outflow), should be 0-1."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        ef_data = {
            "exchange_inflow": _make_exchange_flow_df("inflow"),
            "exchange_outflow": _make_exchange_flow_df("outflow"),
        }
        features = extractor.extract(
            prices,
            meta,
            as_of,
            exchange_flow_data=ef_data,
        )
        ratio = features["exchange_whale_ratio"]
        if not math.isnan(ratio):
            assert 0.0 <= ratio <= 1.0

    def test_zscore_needs_window(self, extractor):
        """Z-score needs >= 30 data points (window default)."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 10, 12, tzinfo=UTC)

        start = datetime(2024, 1, 1, tzinfo=UTC)
        # Only 10 data points — not enough for 30-day window
        short_df = pd.DataFrame(
            {
                "timestamp": [start + timedelta(days=i) for i in range(10)],
                "value": [float(i * 100) for i in range(10)],
            }
        )
        ef_data = {"exchange_inflow": short_df}
        features = extractor.extract(
            prices,
            meta,
            as_of,
            exchange_flow_data=ef_data,
        )
        assert math.isnan(features["exchange_inflow_zscore_7d"])

    def test_reserve_pct_change_sign(self, extractor):
        """Declining reserves → negative pct change."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 15, 12, tzinfo=UTC)

        start = datetime(2024, 1, 1, tzinfo=UTC)
        # Declining reserves
        reserve_df = pd.DataFrame(
            {
                "timestamp": [start + timedelta(days=i) for i in range(15)],
                "value": [1000.0 - i * 10 for i in range(15)],
            }
        )
        ef_data = {"exchange_reserve": reserve_df}
        features = extractor.extract(
            prices,
            meta,
            as_of,
            exchange_flow_data=ef_data,
        )
        # 7-day pct change of declining reserves should be negative
        assert features["exchange_reserve_change_pct"] < 0

    def test_zero_total_flow_protection(self, extractor):
        """If both inflow and outflow are 0, whale_ratio should be NaN."""
        prices = _make_prices()
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        meta = parser.parse("KXBTC-260215-T95000")
        as_of = datetime(2024, 1, 3, 12, tzinfo=UTC)

        start = datetime(2024, 1, 1, tzinfo=UTC)
        zero_df = pd.DataFrame(
            {
                "timestamp": [start + timedelta(days=i) for i in range(5)],
                "value": [0.0] * 5,
            }
        )
        ef_data = {
            "exchange_inflow": zero_df,
            "exchange_outflow": zero_df,
        }
        features = extractor.extract(
            prices,
            meta,
            as_of,
            exchange_flow_data=ef_data,
        )
        assert math.isnan(features["exchange_whale_ratio"])


# ══════════════════════════════════════════════════════════
# Feature Integration
# ══════════════════════════════════════════════════════════


class TestFeatureIntegration:
    def test_total_feature_count(self, extractor):
        assert len(extractor.feature_names()) == 209

    def test_new_features_in_supplementary(self, extractor):
        core = set(extractor.core_feature_names())
        new_features = {
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
        }
        # New features should NOT be in core (they're supplementary)
        assert new_features.isdisjoint(core)

    def test_new_features_in_feature_names(self, extractor):
        names = set(extractor.feature_names())
        expected = {
            "nvt_ratio",
            "mvrv_zscore",
            "active_addresses_change_7d",
            "realized_cap_change_30d",
            "supply_active_pct",
            "exchange_reserve_change_pct",
            "exchange_netflow_ratio",
            "exchange_inflow_zscore_7d",
            "miner_outflow_zscore_7d",
            "exchange_whale_ratio",
        }
        assert expected.issubset(names)

    def test_empty_features_all_nan(self, extractor):
        empty = extractor._empty_features()
        for name in [
            "nvt_ratio",
            "mvrv_zscore",
            "exchange_reserve_change_pct",
            "exchange_whale_ratio",
        ]:
            assert math.isnan(empty[name])
