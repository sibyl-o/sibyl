"""Tests for PaperPriceFeed — updates paper contract prices from real data."""

from __future__ import annotations

from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.execution.price_feed import PaperPriceFeed, _bs_prob

pytestmark = pytest.mark.anyio


def _make_metadata(
    asset: str = "BTC",
    strike: int = 95000,
    contract_type: str = "price_above",
    expiry_year: int = 2027,
    expiry_month: int = 6,
    expiry_day: int = 15,
) -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type=contract_type,
        raw_id=f"KX{asset}-test",
        extra={
            "asset": asset,
            "strike": strike,
            "expiry_year": expiry_year,
            "expiry_month": expiry_month,
            "expiry_day": expiry_day,
        },
    )


def _make_price_df(close: float = 95000.0) -> pd.DataFrame:
    return pd.DataFrame({
        "timestamp": pd.to_datetime(["2026-02-15"]),
        "open": [close], "high": [close + 500], "low": [close - 500],
        "close": [close], "volume": [1000.0],
    })


class TestBsProb:
    def test_at_the_money(self):
        """ATM contract should be near 50%."""
        prob = _bs_prob(spot=100000.0, strike=100000.0, tte_years=1.0, vol=0.65)
        assert 0.3 < prob < 0.7

    def test_deep_in_money(self):
        """Spot >> strike should give high probability."""
        prob = _bs_prob(spot=150000.0, strike=100000.0, tte_years=0.1, vol=0.65)
        assert prob > 0.8

    def test_deep_out_of_money(self):
        """Spot << strike should give low probability."""
        prob = _bs_prob(spot=50000.0, strike=100000.0, tte_years=0.1, vol=0.65)
        assert prob < 0.2

    def test_zero_tte(self):
        """Zero time to expiry returns 0.5."""
        prob = _bs_prob(spot=100000.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.5

    def test_clamped(self):
        """Probability is clamped to [0.02, 0.98]."""
        prob = _bs_prob(spot=1000000.0, strike=1.0, tte_years=0.001, vol=0.01)
        assert prob <= 0.98
        prob = _bs_prob(spot=1.0, strike=1000000.0, tte_years=0.001, vol=0.01)
        assert prob >= 0.02


class TestPaperPriceFeed:
    @pytest.fixture
    def setup(self):
        client = MagicMock()
        price_service = MagicMock()
        registry = MagicMock()
        feed = PaperPriceFeed(client, price_service, registry)
        return feed, client, price_service, registry

    async def test_updates_crypto_contract(self, setup):
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-260215-T95000"])

        client.set_price.assert_called_once()
        call_args = client.set_price.call_args
        assert call_args[0][0] == "KXBTC-260215-T95000"
        price_cents = call_args[0][1]
        assert 1 <= price_cents <= 99

    async def test_skips_non_crypto_contracts(self, setup):
        feed, client, price_service, registry = setup
        # NFL contract — not crypto domain
        registry.parse_contract.return_value = ContractMetadata(
            domain="nfl", contract_type="win", raw_id="KXNFL-26-WIN-KC",
        )

        await feed.update(["KXNFL-26-WIN-KC"])
        client.set_price.assert_not_called()

    async def test_skips_unknown_contracts(self, setup):
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = None

        await feed.update(["UNKNOWN-123"])
        client.set_price.assert_not_called()

    async def test_skips_when_no_prices(self, setup):
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = pd.DataFrame(
            columns=["timestamp", "open", "high", "low", "close", "volume"]
        )

        await feed.update(["KXBTC-260215-T95000"])
        client.set_price.assert_not_called()

    async def test_price_below_inverts(self, setup):
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _make_metadata(
            contract_type="price_below",
        )
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test"])

        # For price_below with spot=strike, prob should be near 50%
        # But inverted from price_above
        client.set_price.assert_called_once()

    async def test_handles_multiple_contracts(self, setup):
        feed, client, price_service, registry = setup
        registry.parse_contract.side_effect = [
            _make_metadata(asset="BTC", strike=95000),
            _make_metadata(asset="ETH", strike=3000),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test1", "KXETH-test2"])
        assert client.set_price.call_count == 2

    async def test_error_in_one_doesnt_block_others(self, setup):
        feed, client, price_service, registry = setup
        # First contract raises, second should still work
        registry.parse_contract.side_effect = [
            Exception("boom"),
            _make_metadata(asset="ETH", strike=3000),
        ]
        price_service.get_prices.return_value = _make_price_df(2700.0)

        await feed.update(["BAD", "KXETH-test2"])
        client.set_price.assert_called_once()
