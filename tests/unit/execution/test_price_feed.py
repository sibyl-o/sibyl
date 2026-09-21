"""Tests for PaperPriceFeed — updates paper contract prices from real data."""

from __future__ import annotations

import asyncio
import math
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.parser import UNVERIFIED_GEOMETRY, CryptoContractParser
from sibyl.execution.price_feed import (
    PaperPriceFeed,
    _bs_band_prob,
    _bs_prob,
    model_init_price,
)

pytestmark = pytest.mark.anyio

# One day to settlement, in years — the horizon every value assertion below is
# pinned at (the feed's own `time_to_expiry_days` is monkeypatched to 1.0 day).
_ONE_DAY_YEARS = 1.0 / 365.25
_BTC_VOL = 0.65  # the feed's _DEFAULT_VOL["BTC"]
_RISK_FREE = 0.045  # the feed's _DEFAULT_RISK_FREE


def _survival(spot: float, strike: float, tte_years: float = _ONE_DAY_YEARS) -> float:
    """Independent Black-Scholes P(S_T > strike), math.erfc only.

    Deliberately NOT `_bs_prob` from the module under test: an oracle that
    calls the code it checks cannot fail. Unclamped — the feed's [0.02, 0.98]
    clamp never binds at the geometries below.
    """
    d2 = (math.log(spot / strike) + (_RISK_FREE - 0.5 * _BTC_VOL**2) * tte_years) / (
        _BTC_VOL * math.sqrt(tte_years)
    )
    return 0.5 * math.erfc(-d2 / math.sqrt(2.0))


def _venue_between(ticker: str, floor: float | None, cap: float | None) -> ContractMetadata:
    """A `between` bracket exactly as the feed receives it in production.

    Built through the real parser from the venue's own fields, so `extra`
    carries what `parse_from_market` puts there (label in `strike`, bounds in
    `floor`/`cap`) and nothing a hand-written fixture might invent.
    """
    market: dict = {"ticker": ticker, "strike_type": "between"}
    if floor is not None:
        market["floor_strike"] = floor
    if cap is not None:
        market["cap_strike"] = cap
    meta = CryptoContractParser().parse_from_market(market)
    assert meta is not None and meta.contract_type == "price_between"
    return meta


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


class TestBsBandProb:
    """`_bs_band_prob` is the mass INSIDE [floor, cap] — the event a Kalshi
    `between` bracket settles on (#2300)."""

    def test_mass_is_the_difference_of_the_two_survivals(self):
        spot, floor, cap = 100000.0, 101000.0, 105000.0
        mass = _bs_band_prob(spot, floor, cap, _ONE_DAY_YEARS, _BTC_VOL)
        assert mass == pytest.approx(_survival(spot, floor) - _survival(spot, cap), abs=1e-12)
        assert round(mass * 100) == 31

    def test_a_ladder_partitions_the_line(self):
        """less tail + betweens + greater tail telescope to exactly 1.

        Bounds sit within a daily sigma of spot so no term is clamped. This
        proves normalization only; event identity is the consumer test's job.
        """
        spot, a, b, c = 100000.0, 98000.0, 100000.0, 102000.0
        less = 1.0 - _bs_prob(spot, a, _ONE_DAY_YEARS, _BTC_VOL)
        band_ab = _bs_band_prob(spot, a, b, _ONE_DAY_YEARS, _BTC_VOL)
        band_bc = _bs_band_prob(spot, b, c, _ONE_DAY_YEARS, _BTC_VOL)
        greater = _bs_prob(spot, c, _ONE_DAY_YEARS, _BTC_VOL)
        assert band_ab is not None and band_bc is not None
        for term in (less, band_ab, band_bc, greater):
            assert 0.02 < term < 0.98  # the clamp is not what makes this sum
        assert less + band_ab + band_bc + greater == pytest.approx(1.0, abs=1e-12)

    def test_clamped_once_on_the_mass_not_per_term(self):
        """Floor deep in the money: P(S > floor) is 1.0 unclamped, 0.98 clamped.

        Subtracting two per-term-clamped survivals posts 49c for a band whose
        mass is 51c; the helper clamps the mass once.
        """
        spot, floor, cap = 100000.0, 50000.0, 100000.0
        mass = _bs_band_prob(spot, floor, cap, _ONE_DAY_YEARS, _BTC_VOL)
        per_term = _bs_prob(spot, floor, _ONE_DAY_YEARS, _BTC_VOL) - _bs_prob(
            spot, cap, _ONE_DAY_YEARS, _BTC_VOL
        )
        assert round(per_term * 100) == 49
        assert round(mass * 100) == 51

    def test_expired_is_intrinsic(self):
        floor, cap = 69700.0, 69799.99
        assert _bs_band_prob(69750.0, floor, cap, 0.0, _BTC_VOL) == 0.98
        assert _bs_band_prob(69699.0, floor, cap, 0.0, _BTC_VOL) == 0.02
        # The venue's own expiration_value for KXBTC-26AUG2909-B69750: it settled NO.
        assert _bs_band_prob(77583.15, floor, cap, 0.0, _BTC_VOL) == 0.02

    @pytest.mark.parametrize(
        ("spot", "floor", "cap"),
        [
            pytest.param(100000.0, 105000.0, 101000.0, id="floor-above-cap"),
            pytest.param(100000.0, 101000.0, 101000.0, id="zero-width"),
            pytest.param(100000.0, 0.0, 101000.0, id="floor-zero"),
            pytest.param(100000.0, 101000.0, -1.0, id="cap-negative"),
            pytest.param(0.0, 101000.0, 105000.0, id="spot-zero"),
        ],
    )
    def test_not_a_band_is_none(self, spot, floor, cap):
        assert _bs_band_prob(spot, floor, cap, _ONE_DAY_YEARS, _BTC_VOL) is None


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

    async def test_price_above_posts_the_survival_value(self, setup, monkeypatch):
        """A `greater` tail at 90,000 with spot 95,000 one day out is ~94c.

        Asymmetric on purpose (spot != strike): at spot == strike both tails
        sit at ~50c and an inversion that never fires is invisible.
        """
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(
            strike=90000, contract_type="price_above"
        )
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test"])

        expected = round(_survival(95000.0, 90000.0) * 100)
        assert expected == 94
        client.set_price.assert_called_once_with("KXBTC-test", expected)

    async def test_price_below_inverts(self, setup, monkeypatch):
        """A `less` tail at 90,000 with spot 95,000 one day out is ~6c, not ~94c.

        The previous body asserted only that set_price was CALLED, so it passed
        whether or not the inversion happened (#2300) — a mutation that made
        the inversion never fire survived the suite.
        """
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(
            strike=90000, contract_type="price_below"
        )
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test"])

        expected = round((1.0 - _survival(95000.0, 90000.0)) * 100)
        assert expected == 6
        client.set_price.assert_called_once_with("KXBTC-test", expected)

    async def test_unverified_geometry_posts_nothing(self, setup, monkeypatch):
        """A parse that names no settlement event gets no price.

        `_parse_string` metadata carries `contract_type=UNVERIFIED_GEOMETRY`
        and a strike LABEL; before #2300 the feed fell through to the tail
        formula and posted P(S > label) for it — the refusal laundered into a
        number.
        """
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(
            strike=95000, contract_type=UNVERIFIED_GEOMETRY
        )
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-test"])

        client.set_price.assert_not_called()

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


class TestBetweenBandPricing:
    """#2300: a `between` bracket is priced as the mass INSIDE the band.

    Kalshi crypto events are a partition — one `less` tail, many `between`
    brackets [floor, cap], one `greater` tail — and a `between` settles YES
    iff the settlement value lands inside its band. Its price is therefore
    P(floor <= S <= cap) = P(S > floor) - P(S > cap). The feed used to post
    P(S > label), the survival value at the ticker label, which for a band is
    its midpoint: a narrow band straddling spot reads ~49c against a true ~2c.

    Every geometry below is one where the right rule and the wrong rule
    cannot agree — a symmetric band centred on spot whose mass happens to be
    ~0.5 would let P(S > mid) coincide with P(inside), so none is used.
    """

    # The contract the issue measured, verified against the venue on
    # 2026-09-21: GET /markets/KXBTC-26AUG2909-B69750 ->
    # strike_type=between, floor_strike=69700, cap_strike=69799.99.
    REAL_TICKER = "KXBTC-26AUG2909-B69750"
    REAL_FLOOR = 69700.0
    REAL_CAP = 69799.99

    @pytest.fixture
    def setup(self, monkeypatch):
        client = MagicMock()
        price_service = MagicMock()
        price_service.refresh = AsyncMock(return_value=0)
        price_service.refresh_iv = AsyncMock(return_value=None)
        price_service.refresh_options_summaries = AsyncMock(return_value=None)
        registry = MagicMock()
        feed = PaperPriceFeed(client, price_service, registry)
        # One day to settlement, exactly — the issue's horizon.
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        return feed, client, price_service, registry

    async def test_real_band_straddling_spot_is_2c_not_49c(self, setup):
        """The issue's own numbers: spot 69,750 inside [69,700, 69,799.99]."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _venue_between(
            self.REAL_TICKER, self.REAL_FLOOR, self.REAL_CAP
        )
        price_service.get_prices.return_value = _make_price_df(69750.0)

        await feed.update([self.REAL_TICKER])

        mass = _survival(69750.0, self.REAL_FLOOR) - _survival(69750.0, self.REAL_CAP)
        midpoint_survival = _survival(69750.0, 69750.0)
        assert round(mass * 100) == 2
        assert round(midpoint_survival * 100) == 49  # what the feed used to post
        client.set_price.assert_called_once_with(self.REAL_TICKER, 2)

    @pytest.mark.parametrize(
        ("spot", "floor", "cap", "label", "expected_cents", "midpoint_cents"),
        [
            # Band entirely ABOVE spot. Three-way discriminator: the true mass
            # is 31c, the midpoint survival 19c, swapped bounds clamp to 1c and
            # the complement of the mass is 69c — no two agree.
            pytest.param(100000.0, 101000.0, 105000.0, 103000, 31, 19, id="band-above-spot"),
            # Band entirely BELOW spot: the midpoint rule posts 81c for a band
            # whose mass is 32c.
            pytest.param(100000.0, 95000.0, 99000.0, 97000, 32, 81, id="band-below-spot"),
        ],
    )
    async def test_band_off_spot_is_priced_as_its_mass(
        self, setup, spot, floor, cap, label, expected_cents, midpoint_cents
    ):
        feed, client, price_service, registry = setup
        ticker = f"KXBTC-26SEP2114-B{label}"
        registry.parse_contract.return_value = _venue_between(ticker, floor, cap)
        price_service.get_prices.return_value = _make_price_df(spot)

        await feed.update([ticker])

        # The oracle and the pinned literal must agree with each other before
        # either is held against the feed.
        assert round((_survival(spot, floor) - _survival(spot, cap)) * 100) == expected_cents
        assert round(_survival(spot, float(label)) * 100) == midpoint_cents
        client.set_price.assert_called_once_with(ticker, expected_cents)

    @pytest.mark.parametrize(
        ("floor", "cap"),
        [
            pytest.param(None, 69799.99, id="floor-missing"),
            pytest.param(69700.0, None, id="cap-missing"),
            pytest.param(None, None, id="both-missing"),
            pytest.param(69799.99, 69700.0, id="floor-above-cap"),
            pytest.param(69700.0, 69700.0, id="zero-width"),
        ],
    )
    async def test_band_with_unusable_bounds_posts_nothing(self, setup, floor, cap):
        """Refuse, do not fall back to a tail price at the label."""
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _venue_between(self.REAL_TICKER, floor, cap)
        price_service.get_prices.return_value = _make_price_df(69750.0)

        await feed.update([self.REAL_TICKER])

        client.set_price.assert_not_called()
