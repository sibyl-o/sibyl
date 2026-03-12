"""Tests for the derivatives fetcher (OKX + Bybit fallback)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.data.derivatives_fetcher import DerivativesFetcher


@pytest.fixture
def fetcher():
    return DerivativesFetcher(timeout=5.0)


# ── Funding rates ────────────────────────────────────────


class TestFundingRatesOKX:
    async def test_fetch_funding_rates_okx(self, fetcher):
        """OKX returns valid funding rate data."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "data": [
                {"fundingRate": "0.0001", "fundingTime": "1700000000000"},
                {"fundingRate": "-0.0002", "fundingTime": "1700028800000"},
            ],
        }

        fetcher._okx = AsyncMock()
        fetcher._okx.get = AsyncMock(return_value=mock_resp)

        rates = await fetcher.fetch_funding_rates("BTC")
        assert len(rates) == 2
        assert rates[0].rate == pytest.approx(0.0001)
        assert rates[1].rate == pytest.approx(-0.0002)
        assert rates[0].timestamp < rates[1].timestamp

    async def test_fetch_funding_rates_bybit_fallback(self, fetcher):
        """OKX fails → Bybit succeeds."""
        fetcher._okx = AsyncMock()
        fetcher._okx.get = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "503",
                request=MagicMock(),
                response=MagicMock(),
            ),
        )

        bybit_resp = MagicMock()
        bybit_resp.raise_for_status = MagicMock()
        bybit_resp.json.return_value = {
            "result": {
                "list": [
                    {
                        "fundingRate": "0.0003",
                        "fundingRateTimestamp": "1700000000000",
                    },
                ],
            },
        }
        fetcher._bybit = AsyncMock()
        fetcher._bybit.get = AsyncMock(return_value=bybit_resp)

        rates = await fetcher.fetch_funding_rates("BTC")
        assert len(rates) == 1
        assert rates[0].rate == pytest.approx(0.0003)

    async def test_fetch_funding_rates_both_fail(self, fetcher):
        """Both OKX and Bybit fail → empty list."""
        fetcher._okx = AsyncMock()
        fetcher._okx.get = AsyncMock(
            side_effect=httpx.ConnectError("OKX down"),
        )
        fetcher._bybit = AsyncMock()
        fetcher._bybit.get = AsyncMock(
            side_effect=httpx.TimeoutException("Bybit timeout"),
        )

        rates = await fetcher.fetch_funding_rates("BTC")
        assert rates == []


# ── Open interest ────────────────────────────────────────


class TestOpenInterest:
    async def test_fetch_open_interest_okx(self, fetcher):
        """OKX rubik endpoint returns array-format OI data."""
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        # OKX rubik format: [ts_ms, oi_contracts, oi_coins, notional_value]
        mock_resp.json.return_value = {
            "data": [
                ["1700000000000", "50000.5", "500.005", "25000250.0"],
                ["1700014400000", "52000.0", "520.0", "26000000.0"],
            ],
        }

        fetcher._okx = AsyncMock()
        fetcher._okx.get = AsyncMock(return_value=mock_resp)

        bars = await fetcher.fetch_open_interest("BTC")
        assert len(bars) == 2
        assert bars[0].oi == pytest.approx(50000.5)
        assert bars[1].oi == pytest.approx(52000.0)

    async def test_fetch_open_interest_bybit_fallback(self, fetcher):
        """OKX fails → Bybit succeeds for OI."""
        fetcher._okx = AsyncMock()
        fetcher._okx.get = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "500",
                request=MagicMock(),
                response=MagicMock(),
            ),
        )

        bybit_resp = MagicMock()
        bybit_resp.raise_for_status = MagicMock()
        bybit_resp.json.return_value = {
            "result": {
                "list": [
                    {"openInterest": "48000.0", "timestamp": "1700000000000"},
                ],
            },
        }
        fetcher._bybit = AsyncMock()
        fetcher._bybit.get = AsyncMock(return_value=bybit_resp)

        bars = await fetcher.fetch_open_interest("BTC")
        assert len(bars) == 1
        assert bars[0].oi == pytest.approx(48000.0)

    async def test_unknown_asset_raises(self, fetcher):
        """Unknown asset raises ValueError."""
        fetcher._okx = AsyncMock()
        with pytest.raises(ValueError, match="Unknown asset"):
            await fetcher.fetch_funding_rates("DOGE")
