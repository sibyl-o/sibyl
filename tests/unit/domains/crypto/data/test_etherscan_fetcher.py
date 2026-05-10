"""Tests for EtherscanFetcher (free-tier ETH exchange-wallet snapshots)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.data.etherscan_fetcher import (
    EXCHANGE_WALLETS,
    WEI_PER_ETH,
    EtherscanFetcher,
)
from sibyl.domains.crypto.data.schema import ExchangeFlowPoint


def _mock_response(status: str, result: Any) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.json.return_value = {"status": status, "message": "OK", "result": result}
    resp.raise_for_status.return_value = None
    return resp


class TestEtherscanFetcherInit:
    def test_default_wallets_cover_top_3_cex(self):
        # Sanity: the default wallet list covers Binance/Coinbase/Kraken
        # and uses non-empty addresses (no placeholder zeros).
        for name in ("binance", "coinbase", "kraken"):
            assert name in EXCHANGE_WALLETS
            addr = EXCHANGE_WALLETS[name]
            assert addr.startswith("0x")
            assert len(addr) == 42  # 0x + 40 hex chars

    def test_no_api_key_logs_and_skips(self, caplog):
        fetcher = EtherscanFetcher(api_key="")
        # fetch_all should short-circuit without raising and return
        # empty lists for every configured wallet.
        import asyncio

        with caplog.at_level("INFO"):
            result = asyncio.run(fetcher.fetch_all())
        assert set(result.keys()) == set(EXCHANGE_WALLETS.keys())
        assert all(v == [] for v in result.values())
        assert any("ETHERSCAN_API_KEY not set" in m for m in caplog.messages)

    def test_custom_wallets_override_defaults(self):
        custom = {"my-cex": "0x" + "0" * 40}
        fetcher = EtherscanFetcher(api_key="dummy", wallets=custom)
        assert fetcher._wallets == custom


class TestFetchBalance:
    @pytest.mark.asyncio
    async def test_returns_eth_not_wei(self):
        fetcher = EtherscanFetcher(api_key="dummy")
        # 1 ETH = 1e18 Wei; verify the conversion
        fetcher._client.get = AsyncMock(  # type: ignore[method-assign]
            return_value=_mock_response("1", str(int(2.5 * WEI_PER_ETH))),
        )
        balance = await fetcher.fetch_balance("0xfeed")
        assert balance == 2.5

    @pytest.mark.asyncio
    async def test_no_api_key_returns_none(self):
        fetcher = EtherscanFetcher(api_key="")
        balance = await fetcher.fetch_balance("0xfeed")
        assert balance is None

    @pytest.mark.asyncio
    async def test_status_zero_returns_none(self):
        """Etherscan's status='0' means error (rate-limit, bad address, etc)."""
        fetcher = EtherscanFetcher(api_key="dummy")
        fetcher._client.get = AsyncMock(  # type: ignore[method-assign]
            return_value=_mock_response("0", "Max rate limit reached"),
        )
        balance = await fetcher.fetch_balance("0xfeed")
        assert balance is None

    @pytest.mark.asyncio
    async def test_http_error_returns_none(self):
        fetcher = EtherscanFetcher(api_key="dummy")
        fetcher._client.get = AsyncMock(  # type: ignore[method-assign]
            side_effect=httpx.ConnectError("dns fail"),
        )
        balance = await fetcher.fetch_balance("0xfeed")
        assert balance is None

    @pytest.mark.asyncio
    async def test_malformed_result_returns_none(self):
        fetcher = EtherscanFetcher(api_key="dummy")
        fetcher._client.get = AsyncMock(  # type: ignore[method-assign]
            return_value=_mock_response("1", "not-a-number"),
        )
        balance = await fetcher.fetch_balance("0xfeed")
        assert balance is None


class TestFetchAll:
    @pytest.mark.asyncio
    async def test_emits_one_point_per_wallet(self):
        """Each wallet snapshot becomes a single-element ExchangeFlowPoint list.

        Downstream: the parquet store accumulates snapshots over time;
        rolling-window code in the extractor diffs consecutive entries to
        derive netflow / inflow / outflow signals.
        """
        fetcher = EtherscanFetcher(api_key="dummy")
        # Mock fetch_balance directly so we don't have to mock per-wallet HTTP
        balances = {"binance": 100.0, "coinbase": 250.0, "kraken": 75.0}

        async def fake_fetch(addr: str) -> float:
            for name, a in EXCHANGE_WALLETS.items():
                if a == addr:
                    return balances[name]
            return 0.0

        fetcher.fetch_balance = fake_fetch  # type: ignore[method-assign]
        result = await fetcher.fetch_all()
        assert set(result.keys()) == set(EXCHANGE_WALLETS.keys())
        for name, expected in balances.items():
            assert len(result[name]) == 1
            point = result[name][0]
            assert isinstance(point, ExchangeFlowPoint)
            assert point.value == expected

    @pytest.mark.asyncio
    async def test_failed_wallet_yields_empty_list(self):
        """A single wallet failure doesn't poison the whole snapshot."""
        fetcher = EtherscanFetcher(api_key="dummy")

        async def fake_fetch(addr: str) -> float | None:
            # binance succeeds, others fail
            if addr == EXCHANGE_WALLETS["binance"]:
                return 42.0
            return None

        fetcher.fetch_balance = fake_fetch  # type: ignore[method-assign]
        result = await fetcher.fetch_all()
        assert len(result["binance"]) == 1
        assert result["binance"][0].value == 42.0
        assert result["coinbase"] == []
        assert result["kraken"] == []
