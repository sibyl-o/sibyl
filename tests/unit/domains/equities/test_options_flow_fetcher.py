"""Tests for OptionsFlowFetcher."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.equities.data.options_flow_fetcher import OptionsFlowFetcher


@pytest.fixture
def fetcher():
    return OptionsFlowFetcher(api_key="test-key", secret_key="test-secret")


# ------------------------------------------------------------------ #
#  Fetch                                                               #
# ------------------------------------------------------------------ #


class TestFetchOptionsFlow:
    @pytest.mark.asyncio
    async def test_fetch_computes_flow(self, fetcher):
        # Mock AlpacaClient
        mock_client = AsyncMock()

        call_contract = SimpleNamespace(symbol="AAPL260320C00200000")
        put_contract = SimpleNamespace(symbol="AAPL260320P00200000")

        mock_client.get_options_chain = AsyncMock(
            side_effect=[
                [call_contract],  # calls
                [put_contract],  # puts
            ]
        )

        call_snap = SimpleNamespace(
            volume=1000,
            open_interest=500,
            implied_volatility=0.3,
            option_type="call",
        )
        put_snap = SimpleNamespace(
            volume=800,
            open_interest=200,
            implied_volatility=0.35,
            option_type="put",
        )
        mock_client.get_options_snapshot = AsyncMock(
            return_value={
                "AAPL260320C00200000": call_snap,
                "AAPL260320P00200000": put_snap,
            },
        )

        fetcher._client = mock_client

        flow = await fetcher.fetch_options_flow("AAPL")
        assert "put_call_ratio" in flow
        assert flow["put_call_ratio"] == 0.8  # 800 / 1000
        assert flow["unusual_volume_flag"] == 1  # 800 > 2 * 200 and 1000 > 2 * 500

    @pytest.mark.asyncio
    async def test_fetch_empty_chain(self, fetcher):
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(return_value=[])
        fetcher._client = mock_client

        flow = await fetcher.fetch_options_flow("AAPL")
        assert flow == {}

    @pytest.mark.asyncio
    async def test_fetch_handles_error(self, fetcher):
        mock_client = AsyncMock()
        mock_client.get_options_chain = AsyncMock(side_effect=RuntimeError("fail"))
        fetcher._client = mock_client

        flow = await fetcher.fetch_options_flow("AAPL")
        assert flow == {}


# ------------------------------------------------------------------ #
#  Signal computation                                                  #
# ------------------------------------------------------------------ #


class TestComputeOptionsSignals:
    def test_empty_flow(self):
        signals = OptionsFlowFetcher.compute_options_signals({})
        assert signals["options_put_call_ratio"] == 1.0
        assert signals["options_iv_percentile"] == 0.5

    def test_with_data(self):
        flow = {
            "put_call_ratio": 1.5,
            "iv_percentile": 0.8,
            "unusual_volume_flag": 1,
            "options_volume_ratio": 50000,
        }
        signals = OptionsFlowFetcher.compute_options_signals(flow)
        assert signals["options_put_call_ratio"] == 1.5
        assert signals["options_iv_percentile"] == 0.8
        assert signals["options_unusual_volume"] == 1.0
        assert signals["options_volume_ratio"] == 50000.0

    def test_none_flow(self):
        signals = OptionsFlowFetcher.compute_options_signals(None)
        assert signals["options_put_call_ratio"] == 1.0
