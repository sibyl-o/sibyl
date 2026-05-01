"""Unit tests for MEVDexFetcher (Pillar 5 — crypto MEV/DEX flow)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from sibyl.domains.crypto.data.mev_dex_fetcher import (
    DEFAULT_POOLS,
    MEV_INSPECT_BASE,
    THE_GRAPH_UNISWAP_V3,
    MEVDexFetcher,
    _as_float,
    _parse_mev_daily,
    _parse_pool_response,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestDefaults:
    def test_default_pools_count(self) -> None:
        assert len(DEFAULT_POOLS) == 5

    def test_default_pools_include_canonical_pairs(self) -> None:
        labels = {label for label, _ in DEFAULT_POOLS}
        assert "USDC-WETH-0.05%" in labels
        assert "WBTC-WETH-0.30%" in labels


# ---------------------------------------------------------------------------
# _as_float
# ---------------------------------------------------------------------------


class TestAsFloat:
    def test_none(self) -> None:
        assert _as_float(None) is None

    def test_int(self) -> None:
        assert _as_float(42) == 42.0

    def test_string(self) -> None:
        assert _as_float("3.14") == pytest.approx(3.14)

    def test_garbage(self) -> None:
        assert _as_float("xyz") is None


# ---------------------------------------------------------------------------
# _parse_mev_daily
# ---------------------------------------------------------------------------


class TestParseMevDaily:
    def test_dict_totals_form(self) -> None:
        data = {
            "totals": {
                "sandwich": 5_000_000.0,
                "arbitrage": 3_000_000.0,
                "liquidation": 1_500_000.0,
                "total": 9_500_000.0,
            }
        }
        out = _parse_mev_daily(data)
        assert out == {
            "mev_sandwich_usd": 5_000_000.0,
            "mev_arbitrage_usd": 3_000_000.0,
            "mev_liquidation_usd": 1_500_000.0,
            "mev_total_usd": 9_500_000.0,
        }

    def test_list_form_aggregates(self) -> None:
        data = [
            {"type": "sandwich", "usd": 100.0},
            {"type": "sandwich", "usd": 50.0},
            {"type": "arbitrage", "usd": 75.0},
            {"type": "liquidation", "usd": 25.0},
            {"type": "unknown_type", "usd": 999.0},  # uncategorised — added to total only
        ]
        out = _parse_mev_daily(data)
        assert out is not None
        assert out["mev_sandwich_usd"] == 150.0
        assert out["mev_arbitrage_usd"] == 75.0
        assert out["mev_liquidation_usd"] == 25.0
        # Total includes the unknown_type
        assert out["mev_total_usd"] == 1249.0

    def test_unknown_shape_returns_none(self) -> None:
        assert _parse_mev_daily("garbage") is None
        assert _parse_mev_daily(None) is None
        assert _parse_mev_daily(42) is None


# ---------------------------------------------------------------------------
# _parse_pool_response
# ---------------------------------------------------------------------------


class TestParsePoolResponse:
    def test_normal_response(self) -> None:
        data = {
            "data": {
                "pool": {
                    "id": "0xabc",
                    "volumeUSD": "1000000000.5",
                    "totalValueLockedUSD": "500000000",
                    "txCount": "12345",
                    "poolDayData": [{"volumeUSD": "5000000", "tvlUSD": "499000000"}],
                }
            }
        }
        out = _parse_pool_response(data)
        assert out is not None
        assert out["dex_pool_volume_usd_total"] == pytest.approx(1_000_000_000.5)
        assert out["dex_pool_tvl_usd"] == pytest.approx(500_000_000)
        assert out["dex_pool_tx_count_total"] == pytest.approx(12345)
        assert out["dex_pool_volume_usd_24h"] == pytest.approx(5_000_000)
        assert out["dex_pool_tvl_usd_24h"] == pytest.approx(499_000_000)

    def test_errors_returns_none(self) -> None:
        assert _parse_pool_response({"errors": [{"message": "bad query"}]}) is None

    def test_missing_pool_returns_none(self) -> None:
        assert _parse_pool_response({"data": {}}) is None
        assert _parse_pool_response({"data": {"pool": None}}) is None

    def test_empty_pool_day_data(self) -> None:
        data = {
            "data": {
                "pool": {
                    "id": "0xabc",
                    "volumeUSD": "1000",
                    "totalValueLockedUSD": "500",
                    "txCount": "10",
                    "poolDayData": [],
                }
            }
        }
        out = _parse_pool_response(data)
        assert out is not None
        # 24h fields are None when poolDayData is empty
        assert out["dex_pool_volume_usd_24h"] is None
        assert out["dex_pool_tvl_usd_24h"] is None


# ---------------------------------------------------------------------------
# fetch() — happy path + error paths
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> MEVDexFetcher:
    return MEVDexFetcher(lookback_days=7)


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_long_format_df(self, fetcher: MEVDexFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", f"{MEV_INSPECT_BASE}/daily-summary")
            return httpx.Response(
                200,
                request=request,
                json={
                    "totals": {
                        "sandwich": 5_000_000,
                        "arbitrage": 3_000_000,
                        "liquidation": 1_500_000,
                        "total": 9_500_000,
                    }
                },
            )

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", THE_GRAPH_UNISWAP_V3)
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "pool": {
                            "id": "0xabc",
                            "volumeUSD": "100",
                            "totalValueLockedUSD": "50",
                            "txCount": "5",
                            "poolDayData": [{"volumeUSD": "10", "tvlUSD": "49"}],
                        }
                    }
                },
            )

        with (
            patch.object(fetcher._client, "get", side_effect=_get),
            patch.object(fetcher._client, "post", side_effect=_post),
        ):
            df = await fetcher.fetch(pools=(("USDC-WETH-0.05%", "0xabc"),))

        # 4 MEV metrics + 5 pool metrics = 9 rows
        assert len(df) == 9
        sources = set(df["source"].unique())
        assert "flashbots_mev_inspect" in sources
        assert "uniswap_v3:USDC-WETH-0.05%" in sources


class TestFetchErrorPaths:
    @pytest.mark.asyncio
    async def test_mev_5xx_does_not_block_dex(self, fetcher: MEVDexFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", f"{MEV_INSPECT_BASE}/daily-summary")
            return httpx.Response(503, request=request, text="boom")

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", THE_GRAPH_UNISWAP_V3)
            return httpx.Response(
                200,
                request=request,
                json={
                    "data": {
                        "pool": {
                            "id": "0x",
                            "volumeUSD": "1",
                            "totalValueLockedUSD": "1",
                            "txCount": "1",
                            "poolDayData": [],
                        }
                    }
                },
            )

        with (
            patch.object(fetcher._client, "get", side_effect=_get),
            patch.object(fetcher._client, "post", side_effect=_post),
        ):
            df = await fetcher.fetch(pools=(("p", "0x"),))

        # MEV side empty, pool side delivered → DataFrame contains only DEX rows
        assert not df.empty
        assert all(s.startswith("uniswap_v3:") for s in df["source"].unique())

    @pytest.mark.asyncio
    async def test_both_sources_down_returns_empty(self, fetcher: MEVDexFetcher) -> None:
        async def _raise(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("network down")

        with (
            patch.object(fetcher._client, "get", side_effect=_raise),
            patch.object(fetcher._client, "post", side_effect=_raise),
        ):
            df = await fetcher.fetch(pools=(("p", "0x"),))

        assert df.empty
        # Empty contract preserved
        assert list(df.columns) == ["date", "source", "metric", "value"]

    @pytest.mark.asyncio
    async def test_subgraph_query_errors_skip_pool(self, fetcher: MEVDexFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", f"{MEV_INSPECT_BASE}/daily-summary")
            return httpx.Response(200, request=request, json={"totals": {}})

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", THE_GRAPH_UNISWAP_V3)
            return httpx.Response(
                200,
                request=request,
                json={"errors": [{"message": "bad query"}]},
            )

        with (
            patch.object(fetcher._client, "get", side_effect=_get),
            patch.object(fetcher._client, "post", side_effect=_post),
        ):
            df = await fetcher.fetch(pools=(("p", "0x"),))

        # MEV totals empty (None values dropped) + pool errored → df empty
        assert df.empty
