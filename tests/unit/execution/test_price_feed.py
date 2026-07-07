"""Tests for PaperPriceFeed — updates paper contract prices from real data."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.execution.price_feed import PaperPriceFeed, _bs_prob, model_init_price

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
    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-02-15"]),
            "open": [close],
            "high": [close + 500],
            "low": [close - 500],
            "close": [close],
            "volume": [1000.0],
        }
    )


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

    def test_zero_tte_itm(self):
        """Zero TTE returns intrinsic: spot > strike → 0.98."""
        prob = _bs_prob(spot=100001.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.98

    def test_zero_tte_otm(self):
        """Zero TTE returns intrinsic: spot < strike → 0.02."""
        prob = _bs_prob(spot=99999.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.02

    def test_zero_tte_atm(self):
        """Zero TTE at-the-money (spot == strike) → 0.02 (not above)."""
        prob = _bs_prob(spot=100000.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.02

    def test_clamped(self):
        """Probability is clamped to [0.02, 0.98]."""
        prob = _bs_prob(spot=1000000.0, strike=1.0, tte_years=0.001, vol=0.01)
        assert prob <= 0.98
        prob = _bs_prob(spot=1.0, strike=1000000.0, tte_years=0.001, vol=0.01)
        assert prob >= 0.02


class TestModelInitPriceContext:
    """model_init_price must pass the domain prediction context to the model —
    without it crypto's _predict_ml saw prices=NoneType and logged the alarming
    $97k-hardcoded / no-price-data warnings at every (re)start."""

    def test_passes_prediction_context_to_model(self):
        meta = _make_metadata()
        model = MagicMock()
        model.predict.return_value = 0.62
        plugin = MagicMock()
        ctx = {"prices": _make_price_df(), "spot_price": 95000.0}
        plugin.get_prediction_context.return_value = ctx

        registry = MagicMock()
        registry.parse_contract.return_value = meta
        registry.get_model_for_contract.return_value = model
        registry.get_plugin.return_value = plugin

        price = model_init_price(registry, "KXBTC-test")

        # context was threaded through (not an empty-context call)
        plugin.get_prediction_context.assert_called_once_with(meta)
        model.predict.assert_called_once_with("KXBTC-test", meta, **ctx)
        assert price == 62  # 0.62 → 62¢

    def test_falls_back_to_50_without_plugin(self):
        meta = _make_metadata()
        model = MagicMock()
        model.predict.return_value = 0.40
        registry = MagicMock()
        registry.parse_contract.return_value = meta
        registry.get_model_for_contract.return_value = model
        registry.get_plugin.return_value = None  # no plugin → empty context

        price = model_init_price(registry, "KXBTC-test")
        model.predict.assert_called_once_with("KXBTC-test", meta)
        assert price == 40


class TestPaperPriceFeed:
    @pytest.fixture
    def setup(self):
        client = MagicMock()
        price_service = MagicMock()
        price_service.refresh = AsyncMock(return_value=0)
        price_service.refresh_iv = AsyncMock(return_value=None)
        price_service.refresh_options_summaries = AsyncMock(return_value=None)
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
            domain="nfl",
            contract_type="win",
            raw_id="KXNFL-26-WIN-KC",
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

    # --- Refresh tests ---

    async def test_refresh_called_for_btc_contracts(self, setup):
        """BTC contracts trigger a refresh for BTC asset."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-260215-T95000"])

        price_service.refresh.assert_any_await("BTC")

    async def test_refresh_called_for_both_assets(self, setup):
        """Mixed BTC + ETH contracts refresh both assets."""
        feed, client, price_service, registry = setup
        registry.parse_contract.side_effect = [
            _make_metadata(asset="BTC", strike=95000),
            _make_metadata(asset="ETH", strike=3000),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test1", "KXETH-test2"])

        price_service.refresh.assert_any_await("BTC")
        price_service.refresh.assert_any_await("ETH")

    async def test_refresh_deduplicates_per_asset(self, setup):
        """Multiple BTC contracts only refresh BTC once."""
        feed, client, price_service, registry = setup
        registry.parse_contract.side_effect = [
            _make_metadata(asset="BTC", strike=95000),
            _make_metadata(asset="BTC", strike=100000),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test1", "KXBTC-test2"])

        # BTC should be refreshed exactly once
        btc_calls = [c for c in price_service.refresh.await_args_list if c.args == ("BTC",)]
        assert len(btc_calls) == 1

    async def test_refresh_error_doesnt_block_updates(self, setup):
        """If refresh fails, contract price updates still proceed."""
        feed, client, price_service, registry = setup
        price_service.refresh = AsyncMock(side_effect=Exception("network error"))
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-260215-T95000"])

        # Price update should still work despite refresh failure
        client.set_price.assert_called_once()

    async def test_no_refresh_for_non_crypto_contracts(self, setup):
        """NFL-only contracts don't trigger any refresh."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = ContractMetadata(
            domain="nfl",
            contract_type="win",
            raw_id="KXNFL-test",
        )

        await feed.update(["KXNFL-26-WIN-KC"])

        price_service.refresh.assert_not_awaited()

    # --- Live IV refresh tests (fix: refresh_iv was never wired live) ---
    # refresh_iv now runs as fire-and-forget tasks (so a slow Deribit call can
    # never stall the trading cycle) — tests drain feed._iv_tasks before
    # asserting the underlying refresh_iv mock was awaited.

    async def test_iv_refreshed_for_each_refreshed_asset(self, setup):
        """update() must live-refresh IV once per refreshed asset — otherwise the
        _iv_cache is frozen at its startup (parquet-preloaded) value for the life
        of the process and every SVI/IV feature runs on stale vol."""
        feed, client, price_service, registry = setup
        registry.parse_contract.side_effect = [
            _make_metadata(asset="BTC", strike=95000),
            _make_metadata(asset="ETH", strike=3000),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test1", "KXETH-test2"])

        # Fire-and-forget: the tasks were created; drain them, then assert.
        assert len(feed._iv_tasks) == 2
        await asyncio.gather(*list(feed._iv_tasks))
        price_service.refresh_iv.assert_any_await("BTC")
        price_service.refresh_iv.assert_any_await("ETH")

    async def test_iv_refresh_deduplicated_per_asset(self, setup):
        """Multiple BTC contracts refresh BTC's IV exactly once."""
        feed, client, price_service, registry = setup
        registry.parse_contract.side_effect = [
            _make_metadata(asset="BTC", strike=95000),
            _make_metadata(asset="BTC", strike=100000),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test1", "KXBTC-test2"])

        await asyncio.gather(*list(feed._iv_tasks))
        btc_iv = [c for c in price_service.refresh_iv.await_args_list if c.args == ("BTC",)]
        assert len(btc_iv) == 1

    async def test_no_iv_refresh_for_non_crypto_contracts(self, setup):
        """NFL-only contracts don't trigger an IV refresh (no asset in the id)."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = ContractMetadata(
            domain="nfl",
            contract_type="win",
            raw_id="KXNFL-test",
        )

        await feed.update(["KXNFL-26-WIN-KC"])

        assert feed._iv_tasks == set()  # no task even created
        await asyncio.sleep(0)
        price_service.refresh_iv.assert_not_awaited()

    async def test_iv_refresh_error_doesnt_break_update(self, setup):
        """An IV refresh failure must never propagate or block OHLCV updates /
        contract pricing — the detached task swallows it. It must also not
        skip the options-summaries refresh (independent guards)."""
        feed, client, price_service, registry = setup
        price_service.refresh_iv = AsyncMock(side_effect=Exception("deribit down"))
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        # Must not raise.
        await feed.update(["KXBTC-260215-T95000"])

        # Draining the detached tasks must not raise either
        # (_refresh_supplementary_safe swallows the failure inside the task).
        await asyncio.gather(*list(feed._iv_tasks))

        # OHLCV refresh still happened and the contract price was still set —
        # and the IV failure did not skip the options-summaries refresh.
        price_service.refresh.assert_any_await("BTC")
        price_service.refresh_options_summaries.assert_any_await("BTC")
        client.set_price.assert_called_once()

    async def test_options_summaries_refreshed_with_iv(self, setup):
        """The detached supplementary task refreshes BOTH IV and the
        per-strike options summaries (whose cache has no other producer)."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-260215-T95000"])
        await asyncio.gather(*list(feed._iv_tasks))

        price_service.refresh_iv.assert_any_await("BTC")
        price_service.refresh_options_summaries.assert_any_await("BTC")

    async def test_update_not_blocked_by_slow_iv_refresh(self, setup):
        """A slow Deribit IV call (up to 2×30s timeouts on the once-per-hour
        real fetch) must NEVER stall the trading cycle: update() returns
        immediately, leaving the refresh running as a detached task."""
        feed, client, price_service, registry = setup

        async def slow_refresh_iv(asset: str) -> None:
            await asyncio.sleep(5)

        price_service.refresh_iv = AsyncMock(side_effect=slow_refresh_iv)
        registry.parse_contract.return_value = _make_metadata()
        price_service.get_prices.return_value = _make_price_df(95000.0)

        # Completes well inside the 5s the refresh task is still sleeping.
        await asyncio.wait_for(feed.update(["KXBTC-260215-T95000"]), timeout=1.0)

        # The task set was populated (fire-and-forget, not awaited inline) and
        # the contract price was still set.
        assert len(feed._iv_tasks) == 1
        client.set_price.assert_called_once()

        # Cancel the still-sleeping task so it doesn't leak past the test.
        tasks = list(feed._iv_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_refresh_assets_bootstraps_iv(self, setup):
        """refresh_assets() (the no-contracts bootstrap path) also seeds IV
        and the per-strike options summaries."""
        feed, client, price_service, registry = setup

        await feed.refresh_assets(["BTC"])

        price_service.refresh.assert_any_await("BTC")
        price_service.refresh_iv.assert_any_await("BTC")
        price_service.refresh_options_summaries.assert_any_await("BTC")
