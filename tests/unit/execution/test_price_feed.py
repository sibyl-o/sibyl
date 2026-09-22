"""Tests for PaperPriceFeed — updates paper contract prices from real data."""

from __future__ import annotations

import asyncio
import logging
import math
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

import sibyl.execution.price_feed as price_feed_module
from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.parser import UNVERIFIED_GEOMETRY, CryptoContractParser
from sibyl.execution.price_feed import (
    _DEFAULT_VOL,
    PaperPriceFeed,
    _bs_band_prob,
    _bs_below_prob,
    _bs_prob,
    _post_cents,
    model_init_price,
)

pytestmark = pytest.mark.anyio

# One day to settlement, in years — the horizon every value assertion below is
# pinned at (the feed's own `time_to_expiry_days` is monkeypatched to 1.0 day).
_ONE_DAY_YEARS = 1.0 / 365.25
_ONE_HOUR_YEARS = _ONE_DAY_YEARS / 24.0
# The asset the default-arm test prices, and the asset the table test guards
# the absence of. ONE definition, because those two only work together: spelled
# twice, renaming it in one place leaves the other guarding an asset nobody
# prices — the guard then passes vacuously while the default-arm test silently
# exercises the KNOWN arm. Four review legs named that two-step drift.
# (`_BTC_VOL` below is deliberately NOT shared with `_DEFAULT_VOL["BTC"]`: it is
# an independent literal oracle, and a divergence there goes red, which is the
# opposite failure mode.)
_UNKNOWN_ASSET = "SOL"

_BTC_VOL = 0.65  # the feed's _DEFAULT_VOL["BTC"]
_ETH_VOL = 0.75  # the feed's _DEFAULT_VOL["ETH"]
_RISK_FREE = 0.045  # the feed's _DEFAULT_RISK_FREE
_FEED_LOGGER = "sibyl.execution.price_feed"


def _survival(
    spot: float, strike: float, tte_years: float = _ONE_DAY_YEARS, vol: float = _BTC_VOL
) -> float:
    """Independent Black-Scholes P(S_T > strike), math.erfc only.

    Deliberately NOT `_bs_prob` from the module under test: an oracle that
    calls the code it checks cannot fail. A bare probability, like the feed's
    helpers: the venue tick is applied to the POSTED price, not here.
    """
    d2 = (math.log(spot / strike) + (_RISK_FREE - 0.5 * vol**2) * tte_years) / (
        vol * math.sqrt(tte_years)
    )
    return 0.5 * math.erfc(-d2 / math.sqrt(2.0))


def _tick(prob: float) -> int:
    """The venue's tick, independently: 1..99 whole cents."""
    return max(1, min(99, round(prob * 100)))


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


def _venue_ladder(lo: float, hi: float, width: float, event: str = "KXBTC-26SEP2115") -> list[dict]:
    """A crypto event's rungs exactly as the venue lists them.

    Geometry read off ``KXBTC-26SEP2115`` on 2026-09-21: the `less` tail's
    ``cap_strike`` IS the first band's ``floor_strike`` (``T70700`` / ``B70750``
    both 70700), consecutive bands are separated by the index's 0.01 tick
    (``70799.99`` / ``70800``), and the `greater` tail's ``floor_strike`` IS
    the last band's ``cap_strike`` (``B89250`` cap 89299.99 / ``T89299.99``).
    """
    markets: list[dict] = [{"ticker": f"{event}-T{lo:g}", "strike_type": "less", "cap_strike": lo}]
    floor = lo
    while floor < hi:
        cap = round(floor + width - 0.01, 2)
        markets.append(
            {
                "ticker": f"{event}-B{floor + width / 2:g}",
                "strike_type": "between",
                "floor_strike": floor,
                "cap_strike": cap,
            }
        )
        floor = round(floor + width, 2)
    top = markets[-1]["cap_strike"]
    markets.append({"ticker": f"{event}-T{top:g}", "strike_type": "greater", "floor_strike": top})
    return markets


def _oracle_prob(market: dict, spot: float, tte_years: float, vol: float = _BTC_VOL) -> float:
    """The independent oracle's probability for one venue rung."""
    if market["strike_type"] == "less":
        return 1.0 - _survival(spot, market["cap_strike"], tte_years, vol)
    if market["strike_type"] == "greater":
        return _survival(spot, market["floor_strike"], tte_years, vol)
    return _survival(spot, market["floor_strike"], tte_years, vol) - _survival(
        spot, market["cap_strike"], tte_years, vol
    )


async def _post_ladder(
    monkeypatch,
    markets: list[dict],
    spot: float,
    tte_days: float,
    *,
    require_all: bool = True,
) -> dict[str, int]:
    """Drive the REAL feed path over a ladder; return {ticker: posted cents}.

    Every rung goes through `parse_from_market` (the production parser), the
    feed's dispatch on `contract_type`, the pricing helper and the posting
    clamp — nothing is computed in the test but the oracle it is compared to.
    ``require_all=False`` returns whatever posted (possibly nothing) instead
    of asserting that every rung did — for the inputs the feed must refuse.
    """
    parser = CryptoContractParser()
    metas = {m["ticker"]: parser.parse_from_market(m) for m in markets}
    assert all(meta is not None for meta in metas.values())
    client = MagicMock()
    price_service = MagicMock()
    price_service.refresh = AsyncMock(return_value=0)
    price_service.refresh_iv = AsyncMock(return_value=None)
    price_service.refresh_options_summaries = AsyncMock(return_value=None)
    price_service.get_prices.return_value = _make_price_df(spot)
    registry = MagicMock()
    registry.parse_contract.side_effect = lambda cid: metas[cid]
    monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: tte_days)
    feed = PaperPriceFeed(client, price_service, registry)
    await feed.update(list(metas))
    posted = {c.args[0]: c.args[1] for c in client.set_price.call_args_list}
    if require_all:
        assert set(posted) == set(metas), "every rung of the partition must post"
    return posted


def _make_metadata(
    asset: str = "BTC",
    strike: object = 95000,
    contract_type: str = "price_above",
    expiry_year: int = 2027,
    expiry_month: int = 6,
    expiry_day: int = 15,
    floor: object = None,
    cap: object = None,
) -> ContractMetadata:
    extra: dict = {
        "asset": asset,
        "strike": strike,
        "expiry_year": expiry_year,
        "expiry_month": expiry_month,
        "expiry_day": expiry_day,
    }
    # `price_between` reads its bounds from `floor`/`cap`, not from `strike`.
    if floor is not None:
        extra["floor"] = floor
    if cap is not None:
        extra["cap"] = cap
    return ContractMetadata(
        domain="crypto",
        contract_type=contract_type,
        raw_id=f"KX{asset}-test",
        extra=extra,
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
        """Zero TTE returns intrinsic: spot > strike → 1.0."""
        prob = _bs_prob(spot=100001.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 1.0

    def test_zero_tte_otm(self):
        """Zero TTE returns intrinsic: spot < strike → 0.0."""
        prob = _bs_prob(spot=99999.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.0

    def test_zero_tte_atm_is_not_above(self):
        """spot == strike at expiry → 0.0: the venue's `greater` is strict.

        ``KXBTC-26SEP2115-T89299.99`` (floor_strike 89299.99) reads "is above
        89299.99" / "$89,300 or above"; the point belongs to the band below.
        """
        prob = _bs_prob(spot=100000.0, strike=100000.0, tte_years=0.0, vol=0.65)
        assert prob == 0.0

    def test_no_floor_no_ceiling(self):
        """A bare probability: deep ITM → 1.0, deep OTM → 0.0, not 0.98 / 0.02.

        The [0.02, 0.98] clamp this replaced put 2c under every rung of a
        partition (TestLadderPartition); the venue tick lives in `_post_cents`.
        """
        assert _bs_prob(spot=1000000.0, strike=1.0, tte_years=0.001, vol=0.01) == pytest.approx(
            1.0, abs=1e-12
        )
        assert _bs_prob(spot=1.0, strike=1000000.0, tte_years=0.001, vol=0.01) == pytest.approx(
            0.0, abs=1e-12
        )

    @pytest.mark.parametrize(
        ("spot", "strike", "tte"),
        [
            pytest.param(0.0, 95000.0, _ONE_DAY_YEARS, id="spot-zero"),
            pytest.param(-1.0, 95000.0, _ONE_DAY_YEARS, id="spot-negative"),
            pytest.param(math.nan, 95000.0, _ONE_DAY_YEARS, id="spot-nan"),
            pytest.param(math.inf, 95000.0, _ONE_DAY_YEARS, id="spot-inf"),
            pytest.param(95000.0, 0.0, _ONE_DAY_YEARS, id="strike-zero"),
            pytest.param(95000.0, math.nan, _ONE_DAY_YEARS, id="strike-nan"),
            pytest.param(95000.0, 90000.0, math.nan, id="tte-nan"),
            pytest.param(0.0, 95000.0, 0.0, id="spot-zero-at-expiry"),
        ],
    )
    def test_degenerate_input_is_none_not_a_coin_flip(self, spot, strike, tte):
        """An input that describes no price gets no probability.

        Two readings, one input (spot 0 — a failed fetch): ``0.5`` (the
        pre-fix answer, a coin-flip that posts 50c on BOTH tails and sums the
        partition to exactly 1.00 — #2309's shape) or ``None`` (refuse, as
        `_bs_band_prob` already did). NaN is the sharper case: ``nan <= 0`` is
        False, so a ``<= 0`` guard lets it through to ``math.log``.
        """
        assert _bs_prob(spot, strike, tte, _BTC_VOL) is None


class TestBsBelowProb:
    """`_bs_below_prob` is P(S < strike): the event a Kalshi `less` tail settles."""

    def test_is_the_complement_while_time_remains(self):
        prob = _bs_below_prob(95000.0, 90000.0, _ONE_DAY_YEARS, _BTC_VOL)
        assert prob == pytest.approx(1.0 - _survival(95000.0, 90000.0), abs=1e-12)
        assert round(prob * 100) == 6

    @pytest.mark.parametrize(
        ("spot", "strike", "tte"),
        [
            pytest.param(0.0, 90000.0, _ONE_DAY_YEARS, id="spot-zero"),
            pytest.param(math.nan, 90000.0, _ONE_DAY_YEARS, id="spot-nan"),
            pytest.param(95000.0, -90000.0, _ONE_DAY_YEARS, id="strike-negative"),
            pytest.param(95000.0, math.inf, _ONE_DAY_YEARS, id="strike-inf"),
            pytest.param(95000.0, 90000.0, math.nan, id="tte-nan"),
            pytest.param(math.nan, 90000.0, 0.0, id="spot-nan-at-expiry"),
        ],
    )
    def test_degenerate_input_is_none_not_a_coin_flip(self, spot, strike, tte):
        """Same contract as `_bs_prob`: refuse, never 0.5 (see TestBsProb)."""
        assert _bs_below_prob(spot, strike, tte, _BTC_VOL) is None

    def test_zero_tte_is_strictly_below(self):
        """At expiry the tail pays iff spot < strike — never AT the strike.

        ``KXBTC-26SEP2115-T70700`` (cap_strike 70700) reads "is below 70700" /
        "$70,699.99 or below". Two readings, one input: `1 - _bs_prob` (the
        pre-fix path) pays 1.0 at spot == 70700; the venue pays 0.
        """
        assert _bs_below_prob(70699.99, 70700.0, 0.0, _BTC_VOL) == 1.0
        assert _bs_below_prob(70700.0, 70700.0, 0.0, _BTC_VOL) == 0.0
        assert _bs_below_prob(70700.01, 70700.0, 0.0, _BTC_VOL) == 0.0

    def test_shared_bound_pays_exactly_one_rung(self):
        """The tail's cap IS the first band's floor at the venue (both 70700).

        At spot == 70700 the tail pays 0 and the band pays 1; the sum is 1,
        not 2 (the pre-fix `1 - _bs_prob` + inclusive band) and not 0 (a band
        made `floor < spot`, which the venue's record refutes).
        """
        tail = _bs_below_prob(70700.0, 70700.0, 0.0, _BTC_VOL)
        band = _bs_band_prob(70700.0, 70700.0, 70799.99, 0.0, _BTC_VOL)
        assert (tail, band) == (0.0, 1.0)


class TestPostCents:
    """`_post_cents` is the venue's tick — the ONE clamp on the crypto path."""

    @pytest.mark.parametrize(
        ("prob", "cents"),
        [
            (0.0, 1),
            (0.004, 1),  # rounds to 0 → the tick floors it
            (0.006, 1),
            (0.02, 2),
            (0.5, 50),
            (0.994, 99),
            (0.996, 99),  # rounds to 100 → the tick caps it
            (1.0, 99),
        ],
    )
    def test_tick(self, prob, cents):
        assert _post_cents(prob) == cents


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

        Helper-level normalization only; the posted partition over the real
        path is TestLadderPartition, and event identity is the consumer test's
        job.
        """
        spot, a, b, c = 100000.0, 98000.0, 100000.0, 102000.0
        less = _bs_below_prob(spot, a, _ONE_DAY_YEARS, _BTC_VOL)
        band_ab = _bs_band_prob(spot, a, b, _ONE_DAY_YEARS, _BTC_VOL)
        band_bc = _bs_band_prob(spot, b, c, _ONE_DAY_YEARS, _BTC_VOL)
        greater = _bs_prob(spot, c, _ONE_DAY_YEARS, _BTC_VOL)
        assert band_ab is not None and band_bc is not None
        assert less + band_ab + band_bc + greater == pytest.approx(1.0, abs=1e-12)

    def test_a_deep_itm_floor_keeps_its_full_mass(self):
        """Floor deep in the money: P(S > floor) is 1.0; the band's mass is 51c.

        Clamping each survival to [0.02, 0.98] BEFORE subtracting (the
        per-term reading) posts 49c for it and credits the missing 2c to the
        tail below — the partition still sums to 1, the rung is wrong.
        """
        spot, floor, cap = 100000.0, 50000.0, 100000.0
        mass = _bs_band_prob(spot, floor, cap, _ONE_DAY_YEARS, _BTC_VOL)
        per_term = min(0.98, max(0.02, _survival(spot, floor))) - min(
            0.98, max(0.02, _survival(spot, cap))
        )
        assert round(per_term * 100) == 49
        assert round(mass * 100) == 51
        assert mass == pytest.approx(_survival(spot, floor) - _survival(spot, cap), abs=1e-12)

    def test_no_floor_under_a_deep_otm_band(self):
        """A band eight sigma out one hour from settlement has mass ~0, not 0.02.

        The clamp this replaced floored every such rung at 2c; on a 42-rung
        ladder that is 0.48 of manufactured probability (TestLadderPartition).
        """
        mass = _bs_band_prob(100000.0, 110000.0, 110249.99, _ONE_HOUR_YEARS, _BTC_VOL)
        assert mass is not None
        assert mass < 1e-9
        assert _post_cents(mass) == 1  # the venue tick, applied at posting

    def test_expired_is_intrinsic_and_inclusive_at_both_bounds(self):
        """Inside → 1.0, outside → 0.0, and each bound belongs to the band.

        The venue: ``floor_strike`` is "Minimum expiration value that leads to
        a YES settlement", ``cap_strike`` the maximum; and on the settled
        record ``KXXRP-26SEP2008-B1.3899500`` [1.38, 1.3999] paid YES at an
        expiration_value of exactly 1.3800 (1 of 75 rungs; [1.36, 1.3799] and
        both tails paid NO), ``KXXRP-26SEP1819-B1.3899500`` at exactly 1.3999.
        """
        floor, cap = 69700.0, 69799.99
        assert _bs_band_prob(69750.0, floor, cap, 0.0, _BTC_VOL) == 1.0
        assert _bs_band_prob(69699.99, floor, cap, 0.0, _BTC_VOL) == 0.0
        assert _bs_band_prob(69800.0, floor, cap, 0.0, _BTC_VOL) == 0.0
        # The venue's own expiration_value for KXBTC-26AUG2909-B69750: it settled NO.
        assert _bs_band_prob(77583.15, floor, cap, 0.0, _BTC_VOL) == 0.0
        # The bounds themselves, as the XRP record settled them.
        assert _bs_band_prob(1.38, 1.38, 1.3999, 0.0, _BTC_VOL) == 1.0
        assert _bs_band_prob(1.3999, 1.38, 1.3999, 0.0, _BTC_VOL) == 1.0

    @pytest.mark.parametrize(
        ("spot", "floor", "cap"),
        [
            pytest.param(100000.0, 105000.0, 101000.0, id="floor-above-cap"),
            pytest.param(100000.0, 101000.0, 101000.0, id="zero-width"),
            pytest.param(100000.0, 0.0, 101000.0, id="floor-zero"),
            pytest.param(100000.0, 101000.0, -1.0, id="cap-negative"),
            pytest.param(0.0, 101000.0, 105000.0, id="spot-zero"),
            pytest.param(math.nan, 101000.0, 105000.0, id="spot-nan"),
            pytest.param(math.inf, 101000.0, 105000.0, id="spot-inf"),
            pytest.param(100000.0, math.nan, 105000.0, id="floor-nan"),
            pytest.param(100000.0, 101000.0, math.inf, id="cap-inf"),
        ],
    )
    def test_not_a_band_is_none(self, spot, floor, cap):
        assert _bs_band_prob(spot, floor, cap, _ONE_DAY_YEARS, _BTC_VOL) is None

    def test_a_nan_horizon_is_none(self):
        assert _bs_band_prob(100000.0, 101000.0, 105000.0, math.nan, _BTC_VOL) is None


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

    @pytest.mark.parametrize(
        "spot",
        [
            pytest.param(0.0, id="zero"),
            pytest.param(-1.0, id="negative"),
            pytest.param(math.nan, id="nan"),
            pytest.param(math.inf, id="inf"),
        ],
    )
    async def test_degenerate_spot_posts_nothing_on_any_rung(self, monkeypatch, caplog, spot):
        """A spot that is not a price gets no book — not a coin-flip book.

        Two readings, one input (spot 0.0 from a failed fetch), on the 42-rung
        BTC ladder: the pre-fix helpers return 0.5 for the tails and None for
        the bands, so the feed posts EXACTLY two rungs at 50c — a partition
        summing to 1.00 that passes every mass check while being certainly
        wrong (#2309's shape in a sibling module). The fix posts nothing and
        says why at debug. NaN is the input a ``spot <= 0`` guard cannot see:
        ``nan <= 0`` is False.
        """
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        ladder = _venue_ladder(lo=95_000.0, hi=105_000.0, width=250.0)
        posted = await _post_ladder(monkeypatch, ladder, spot, 1.0 / 24.0, require_all=False)
        assert posted == {}, f"the feed posted a book for spot {spot!r}: {posted}"
        assert any("refuses" in r.message and "spot" in r.message for r in caplog.records)

    @pytest.mark.parametrize("spot", [0.0, math.nan])
    async def test_degenerate_spot_is_refused_by_inspection_not_by_crash(
        self, setup, monkeypatch, spot
    ):
        """`_update_one` RETURNS on a bad spot; it does not raise into the
        per-contract ``except`` in `update()`.

        On the pre-fix path a NaN spot reached ``round(nan * 100)`` and raised
        ``ValueError`` — swallowed by `update()`, so the pass survived, but
        as a traceback at debug per contract per cycle, not as a refusal. The
        input that separates the two readings is the direct call.
        """
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(strike=90000)
        price_service.get_prices.return_value = _make_price_df(spot)

        feed._update_one("KXBTC-test")  # must not raise

        client.set_price.assert_not_called()

    @pytest.mark.parametrize(
        ("strike", "refused_by"),
        [
            # `_as_bound` screens these: not a float at all, or not finite.
            pytest.param("abc", "is not a number", id="string"),
            pytest.param(None, "is not a number", id="none"),
            pytest.param(math.nan, "is not a number", id="nan"),
            pytest.param(math.inf, "is not a number", id="inf"),
            # These are perfectly good floats, so they pass `_as_bound` and are
            # refused one layer later by the helper's `_is_price`.
            pytest.param(0, "is not a price", id="zero"),
            pytest.param(-90000, "is not a price", id="negative"),
        ],
    )
    @pytest.mark.parametrize("contract_type", ["price_above", "price_below"])
    async def test_tail_strike_that_is_not_a_price_is_refused_without_raising(
        self, setup, monkeypatch, caplog, strike, contract_type, refused_by
    ):
        """The tail path routes its strike through `_as_bound`, like the band.

        Pre-fix the tail read ``extra["strike"]`` raw: a string or None raised
        ``TypeError`` on ``strike <= 0`` and NaN passed that guard into
        ``math.log`` — both refused by crash, not by inspection — and a zero
        strike returned silently. Now every one of them returns, posts nothing,
        and leaves one debug line.

        The expected message is parametrized, not shared, because there are TWO
        guards here and a single `"strike" in msg` assertion could not tell them
        apart: dropping `math.isfinite` from `_as_bound` let NaN and inf fall
        through to `_is_price`, which refused them with the other message, and
        the test stayed green (measured 2026-09-21). Naming which layer refuses
        each input is what makes the two-layer story checkable rather than
        narrated.
        """
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(
            strike=strike, contract_type=contract_type
        )
        price_service.get_prices.return_value = _make_price_df(95000.0)

        feed._update_one("KXBTC-test")  # must not raise

        client.set_price.assert_not_called()
        assert any(
            "refuses" in r.message and "strike" in r.message and refused_by in r.message
            for r in caplog.records
        ), [r.message for r in caplog.records]

    async def test_unrecognised_contract_type_posts_nothing_and_warns_once(
        self, setup, monkeypatch, caplog
    ):
        """A type that names no settlement event is an ERROR, once per type.

        Pre-fix the ``else: return`` logged nothing: a parser regression that
        stopped emitting ``price_*`` types would have turned all crypto pricing
        dark with zero signal. One line per type per feed — a 42-rung ladder
        every cycle must not be 42 lines every cycle.

        BOTH types repeat here. With ``generic`` alone repeated, the dedupe was
        only ever evaluated for the first type, so hardcoding
        ``self._warned_types.add("generic")`` stayed green; the second type's
        second rung is what forces the set to be keyed on the argument.
        """
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        feed, client, price_service, registry = setup
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.side_effect = [
            _make_metadata(contract_type="generic"),
            _make_metadata(contract_type="generic"),
            _make_metadata(contract_type=UNVERIFIED_GEOMETRY),
            _make_metadata(contract_type=UNVERIFIED_GEOMETRY),
        ]
        price_service.get_prices.return_value = _make_price_df(95000.0)

        await feed.update(["KXBTC-a", "KXBTC-b", "KXBTC-c", "KXBTC-d"])

        client.set_price.assert_not_called()
        reported = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert [("generic" in r.message, UNVERIFIED_GEOMETRY in r.message) for r in reported] == [
            (True, False),
            (False, True),
        ], [r.message for r in reported]
        assert "KXBTC-a" in reported[0].message
        assert "KXBTC-c" in reported[1].message

    async def test_a_second_feed_warns_about_the_same_type(self, monkeypatch, caplog):
        """The dedupe is per FEED, not per class.

        Moving `_warned_types` to a class attribute survives the once-per-type
        test above, because that test builds one feed (measured 2026-09-21).
        The consequence is silent: a second paper book hitting the same parser
        regression would never say so. Two feeds, one type, two lines.
        """
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)

        def _fresh_feed():
            client = MagicMock()
            price_service = MagicMock()
            price_service.refresh = AsyncMock(return_value=0)
            price_service.refresh_iv = AsyncMock(return_value=None)
            price_service.refresh_options_summaries = AsyncMock(return_value=None)
            price_service.get_prices.return_value = _make_price_df(95000.0)
            registry = MagicMock()
            registry.parse_contract.return_value = _make_metadata(contract_type="generic")
            return PaperPriceFeed(client, price_service, registry)

        await _fresh_feed().update(["KXBTC-a"])
        await _fresh_feed().update(["KXBTC-b"])

        reported = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(reported) == 2, [r.message for r in reported]
        assert "KXBTC-a" in reported[0].message
        assert "KXBTC-b" in reported[1].message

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
            # is 31c, the midpoint survival 19c, swapped bounds are refused and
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
    async def test_band_with_unusable_bounds_posts_nothing(self, setup, caplog, floor, cap):
        """Refuse, do not fall back to a tail price at the label — and say so
        at debug, so a parser that stopped filling ``floor``/``cap`` is
        visible in the log rather than as a silently empty book."""
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        feed, client, price_service, registry = setup
        registry.parse_contract.return_value = _venue_between(self.REAL_TICKER, floor, cap)
        price_service.get_prices.return_value = _make_price_df(69750.0)

        await feed.update([self.REAL_TICKER])

        client.set_price.assert_not_called()
        assert any(
            "refuses" in r.message and self.REAL_TICKER in r.message for r in caplog.records
        ), [r.message for r in caplog.records]


class TestLadderPartition:
    """A crypto event is a PARTITION: exactly one rung settles YES, so the
    prices the feed posts for its rungs must sum to ~1.

    The ladder is a BTC hourly event as the venue lists one (`_venue_ladder`):
    spot 100,000, one `less` tail, 40 `between` bands of width 250 spanning
    +/-5,000, one `greater` tail, vol 0.65, one hour to settlement. It is
    deliberately WIDE: 24 of its 42 rungs carry true mass below 0.001, which
    is what a probability floor cannot hide behind. Every rung is priced over
    the real path — production parser, feed dispatch, helper, posting clamp.

    Two readings, one ladder. Clamp the PROBABILITY (the [0.02, 0.98] clamp
    the feed shipped with, applied once on the mass): 32 of 42 rungs post 2c
    and the ladder posts 1.57 of probability. Clamp the POSTED PRICE to the
    venue's tick (1..99c, `_post_cents`): 30 rungs post 1c and the ladder
    posts 1.27 — one tick per rung that rounds to zero, the venue's own
    representation limit, and nothing more.
    """

    SPOT = 100_000.0
    TTE_DAYS = 1.0 / 24.0

    @pytest.fixture
    def ladder(self) -> list[dict]:
        markets = _venue_ladder(lo=95_000.0, hi=105_000.0, width=250.0)
        assert len(markets) == 42
        return markets

    @pytest.fixture
    async def posted(self, monkeypatch, ladder) -> dict[str, int]:
        return await _post_ladder(monkeypatch, ladder, self.SPOT, self.TTE_DAYS)

    def test_the_ladder_is_wide_enough_to_see_a_floor(self, ladder):
        """Guard on the fixture, from the oracle: a ladder whose every rung
        rounds to a whole cent above zero could not tell a floor from a tick."""
        below_half_cent = sum(
            1 for m in ladder if _oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS) < 0.005
        )
        assert below_half_cent >= 20

    async def test_posted_values_sum_to_one_within_the_venue_tick(self, posted):
        """|sum - 1| is bounded by one tick per rung, and the excess is
        explained by the rungs sitting AT the tick floor: each of those may
        carry up to 0.01 of representation error, every other rung up to
        0.005 of rounding. A probability floor breaks the bound at once."""
        n = len(posted)
        at_floor = sum(1 for cents in posted.values() if cents == 1)
        total = sum(posted.values()) / 100.0
        upper = 1.0 + 0.01 * at_floor + 0.005 * (n - at_floor)
        lower = 1.0 - 0.005 * n
        assert lower <= total <= upper, (
            f"the feed posted {total:.4f} of probability over a partition of {n} rungs "
            f"({at_floor} at the 1c tick); the venue tick allows [{lower:.4f}, {upper:.4f}]"
        )

    async def test_every_rung_posts_its_own_mass_at_the_venue_tick(self, ladder, posted):
        """Rung by rung: the posted price is the oracle's probability at the
        tick — no floor, no ceiling, no per-term shave at the extremes."""
        mismatched = {
            m["ticker"]: (posted[m["ticker"]], _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS)))
            for m in ladder
            if posted[m["ticker"]] != _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS))
        }
        assert mismatched == {}, f"(posted, expected) per rung: {mismatched}"

    async def test_the_expired_ladder_posts_no_book(self, monkeypatch, ladder):
        """At close_time the feed posts NOTHING — no winner, no losers.

        Two readings, one ladder at tte 0 with spot 100,000 ON the floor of
        ``B100125`` [100000, 100249.99] (inclusive, so that band is the
        winner). Intrinsic from our own spot (the pre-fix path, measured
        2026-09-21): the winner posts 99 and each of the 41 losers posts 1.
        No book (this path): the venue stops trading at close_time and the
        settlement is the settler's job from Kalshi's own ``result``
        (`settlement_poller`, `_settle_crypto_brackets` — which records a
        unanimous panel rejection of spot-at-expiry as a settlement source).
        Every loser is pinned here, not just the winner: the assertion is on
        the whole book.

        The reason is the SETTLEMENT SOURCE, not the posted sum. That 99 + 41x1
        = 140c book against a partition paying 100 is NOT what this refusal
        fixes: `test_one_second_before_close_the_ladder_still_posts` asserts
        the identical 140c one second earlier. The over-round is the 1c tick
        floor in `_post_cents` across many near-zero rungs, present at every
        concentrated horizon, and it survives this PR untouched.
        """
        posted = await _post_ladder(monkeypatch, ladder, self.SPOT, 0.0, require_all=False)
        assert posted == {}, (
            f"the feed posted {len(posted)} rungs summing to {sum(posted.values())}c "
            f"for an event past its close_time"
        )

    async def test_one_second_before_close_the_ladder_still_posts(self, monkeypatch, ladder):
        """The expiry refusal is a boundary, not a blanket: one second out the
        continuous model has all but decided the event and every rung posts —
        the containing band at 99c and the rest at the 1c tick. Spot 100,125
        is the band's CENTRE, not its floor: ON a bound the continuous model
        splits the point 50/50 between neighbours (`TestExpiryBoundary`)."""
        posted = await _post_ladder(monkeypatch, ladder, 100_125.0, 1.0 / 86400.0)
        assert len(posted) == 42
        assert posted["KXBTC-26SEP2115-B100125"] == 99
        assert sum(1 for cents in posted.values() if cents == 1) == 41
        # The over-round, pinned so the claim above cannot rot into prose: this
        # book sums to exactly what the refused close_time intrinsic summed to.
        # `test_the_expired_ladder_posts_no_book` used to justify the refusal by
        # this number; it cannot, because the number is right here, one second
        # earlier, on the path this PR keeps. 1c floor x 41 losers + 99.
        assert sum(posted.values()) == 140, (
            "a 42-rung partition pays 100; this book posts the 1c floor on 41 "
            "certain losers plus 99 on the winner"
        )


class TestExpiryBoundary:
    """At close_time the feed posts nothing, whatever the spot — on a bound,
    inside a band, or OFF the venue's 0.01 settlement grid.

    The rungs are the venue's own (bottom of ``KXBTC-26SEP2115``, 2026-09-21):
    ``T70700`` `less` cap 70700; ``B70750`` [70700, 70799.99]; ``B70850``
    [70800, 70899.99]; and a `greater` tail whose floor is the last cap. The
    venue's geometry (strict tails, inclusive band, the shared point pays the
    band — settled ``KXXRP-26SEP2008-B1.3899500`` [1.38, 1.3999] YES at
    exactly 1.3800) is pinned on the helpers (`TestBsBelowProb`,
    `TestBsBandProb`), which state the settlement rule for an EXACT
    settlement value. The feed never has one: its spot is a Binance bar, not
    the venue's ``expiration_value``, so at close_time it declines to price.

    Two readings, one input. Spot 70799.995 — between ``B70750``'s cap
    70799.99 and ``B70850``'s floor 70800, a value the venue cannot settle at
    (it prints on a 0.01 grid) but this feed's real-valued spot can land on:
    the intrinsic path (pre-fix) pays NO rung and posts 1c on every one, a
    book of certain losers with no winner, 4c for a partition that pays 100;
    the refusal (this path) posts nothing at all.
    """

    LADDER = [
        {"ticker": "KXBTC-26SEP2115-T70700", "strike_type": "less", "cap_strike": 70700.0},
        {
            "ticker": "KXBTC-26SEP2115-B70750",
            "strike_type": "between",
            "floor_strike": 70700.0,
            "cap_strike": 70799.99,
        },
        {
            "ticker": "KXBTC-26SEP2115-B70850",
            "strike_type": "between",
            "floor_strike": 70800.0,
            "cap_strike": 70899.99,
        },
        {"ticker": "KXBTC-26SEP2115-T70899.99", "strike_type": "greater", "floor_strike": 70899.99},
    ]

    @pytest.mark.parametrize(
        "spot",
        [
            pytest.param(70699.99, id="one-tick-under-the-shared-bound"),
            pytest.param(70700.00, id="ON-the-tail-band-bound"),
            pytest.param(70750.00, id="inside-a-band"),
            pytest.param(70799.99, id="ON-a-band-cap"),
            pytest.param(70799.995, id="OFF-the-grid-between-two-bands"),
            pytest.param(70800.00, id="ON-a-band-floor"),
            pytest.param(70899.99, id="ON-the-band-greater-bound"),
            pytest.param(70900.00, id="one-tick-over-the-shared-bound"),
        ],
    )
    async def test_nothing_posts_at_close_time(self, monkeypatch, caplog, spot):
        caplog.set_level(logging.DEBUG, logger=_FEED_LOGGER)
        posted = await _post_ladder(monkeypatch, self.LADDER, spot, 0.0, require_all=False)

        assert posted == {}, f"at spot {spot} past close_time the feed posted {posted}"
        assert any("close_time" in r.message for r in caplog.records), [
            r.message for r in caplog.records
        ]

    def test_the_off_grid_spot_is_the_seam_the_intrinsic_path_falls_through(self):
        """The control for the off-grid case, on the helpers: between two
        bands' bounds a real-valued spot satisfies NEITHER band — the seam a
        feed that priced at expiry from its own spot would fall through.
        (The tail-band seams are watertight because they SHARE a bound.) The
        feed avoids this by not pricing at close_time, not by patching it."""
        assert _bs_band_prob(70799.995, 70700.0, 70799.99, 0.0, _BTC_VOL) == 0.0
        assert _bs_band_prob(70799.995, 70800.0, 70899.99, 0.0, _BTC_VOL) == 0.0

    async def test_on_the_shared_bound_one_second_out_the_model_splits_the_point(self, monkeypatch):
        """Just BEFORE close_time the feed still prices, and at spot 70700.00
        — the bound ``T70700`` (cap) and ``B70750`` (floor) share — one
        second out the continuous model gives each ~0.5: it cannot say strict
        vs inclusive (the point has no mass), so the book is 50 + 50 + 1 + 1.
        That is why the venue's rule for the point is stated on the helpers
        and never needed on this path: the feed does not price AT close."""
        posted = await _post_ladder(monkeypatch, self.LADDER, 70700.0, 1.0 / 86400.0)
        assert posted["KXBTC-26SEP2115-B70750"] == 50
        assert posted["KXBTC-26SEP2115-T70700"] == 50
        assert posted["KXBTC-26SEP2115-B70850"] == 1
        assert posted["KXBTC-26SEP2115-T70899.99"] == 1


class TestVolByAsset:
    """Each asset is priced at ITS vol — a mutation no ladder test can see.

    A partition's posted sum is vol-invariant by construction: any sigma
    yields a distribution whose rungs sum to 1, so `TestLadderPartition`
    cannot tell ``vol = _DEFAULT_VOL.get(asset, 0.65)`` from ``vol = 0.65``,
    and every feed fixture that pins a VALUE is BTC, where the two coincide
    (the one ETH fixture above asserts only a call count). This is the
    ETH ladder the venue lists — ``KXETH-26SEP2117`` read 2026-09-21: `less`
    cap 1790, 38 `between` bands of width 40 (``1790-1829.99`` ...), `greater`
    floor 3309.99, 40 rungs — priced one hour out with spot 2,545 (five
    dollars under the bound ``B2530`` [2510, 2549.99] shares with ``B2570``,
    asymmetric on purpose).

    Two readings, one ladder. ETH at its own vol 0.75: ``B2530`` posts 56c.
    ETH at BTC's 0.65: ``B2530`` posts 59c, and three rungs differ at the
    tick — while BOTH books sum to 136c, which is the whole point.
    """

    SPOT = 2_545.0
    TTE_DAYS = 1.0 / 24.0
    ATM = "KXETH-26SEP2117-B2530"

    @pytest.fixture
    def ladder(self) -> list[dict]:
        markets = _venue_ladder(lo=1_790.0, hi=3_310.0, width=40.0, event="KXETH-26SEP2117")
        assert len(markets) == 40
        atm = next(m for m in markets if m["ticker"] == self.ATM)
        assert (atm["floor_strike"], atm["cap_strike"]) == (2_510.0, 2_549.99)
        return markets

    def test_the_two_vols_are_told_apart_at_the_tick_but_not_by_the_sum(self, ladder):
        """Guard on the fixture, from the oracle alone: the ATM band separates
        the vols by three ticks; the sums do not separate them at all."""
        at_eth = {
            m["ticker"]: _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS, _ETH_VOL))
            for m in ladder
        }
        at_btc = {
            m["ticker"]: _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS, _BTC_VOL))
            for m in ladder
        }
        assert (at_eth[self.ATM], at_btc[self.ATM]) == (56, 59)
        assert sum(1 for t in at_eth if at_eth[t] != at_btc[t]) == 3
        assert sum(at_eth.values()) == sum(at_btc.values()) == 136

    def test_the_default_is_btcs_vol_and_the_table_holds_both_assets(self):
        """The FALLBACK, which no ladder can reach.

        `vol = _DEFAULT_VOL.get(asset, _DEFAULT_VOL["BTC"])` has three parts
        and the ladders above exercise only two: BTC and ETH are both keys, so
        the default arm is never taken.

        This test does NOT pin the call-site literal tightly, and cannot — a
        digital's vol sensitivity at these horizons is ~0.33c per 0.01 of vol,
        under the tick's half-cent resolution, so an exact-cents assertion
        cannot separate 0.65 from 0.66 (measured 2026-09-21). The call site now
        reads `_DEFAULT_VOL["BTC"]` instead of a copy of its value, which
        removes the drift structurally rather than testing for it. What is left
        to assert is the entries a reader relies on, with the values the feed's
        comments quote.

        Membership + per-key values, not whole-table equality: a legitimate
        third asset should not turn this red, because a red test whose fix is
        "delete the assertion" protects nothing.

        The third assertion is a PREMISE GUARD, not a fallback check. An earlier
        version asserted `_DEFAULT_VOL.get("DOGE", _DEFAULT_VOL["BTC"]) ==
        _DEFAULT_VOL["BTC"]`, which is `X == X` for any dict lacking the key —
        it exercised `dict.get`, not this module.
        Worse, its only red mode was a third asset carrying a different vol,
        i.e. exactly the case the paragraph above calls legitimate: a booby
        trap whose fix would be deleting the assertion.
        What actually needs guarding is the SIBLING test's premise.
        `test_an_asset_absent_from_the_table_prices_at_the_default` prices
        `_UNKNOWN_ASSET` to reach the default arm; if that asset were ever added
        to the table, it would silently exercise the KNOWN arm and stay green
        while pinning nothing. The unknown-asset behaviour itself is pinned
        there, through the feed, not here. Both sites read the one module-level
        name, so a rename cannot leave this guarding an asset nobody prices.
        """
        assert _DEFAULT_VOL["BTC"] == 0.65
        assert _DEFAULT_VOL["ETH"] == 0.75
        assert _UNKNOWN_ASSET not in _DEFAULT_VOL, (
            f"test_an_asset_absent_from_the_table_prices_at_the_default uses "
            f"{_UNKNOWN_ASSET!r} as its unknown asset; adding it here would make that "
            f"test exercise the known arm and pass without testing the default at all. "
            f"Point _UNKNOWN_ASSET at an asset the table does not carry."
        )

    async def test_an_asset_absent_from_the_table_prices_at_the_default(self, monkeypatch):
        """...and the fallback is reached through the feed, not just asserted.

        A `_UNKNOWN_ASSET` contract with no `_DEFAULT_VOL` entry must post the
        price BTC's vol implies. This is the only test that takes the default
        arm, so it is the only one that can see a mutation to it — which is why
        its premise (that the asset really is absent) is guarded in the table
        test above rather than assumed here.
        """
        client = MagicMock()
        price_service = MagicMock()
        price_service.refresh = AsyncMock(return_value=0)
        price_service.refresh_iv = AsyncMock(return_value=None)
        price_service.refresh_options_summaries = AsyncMock(return_value=None)
        registry = MagicMock()
        feed = PaperPriceFeed(client, price_service, registry)
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(asset=_UNKNOWN_ASSET, strike=200)
        price_service.get_prices.return_value = _make_price_df(210.0)

        await feed.update([f"KX{_UNKNOWN_ASSET}-test"])

        expected = _tick(_survival(210.0, 200.0, 1.0 / 365.25, _BTC_VOL))
        client.set_price.assert_called_once_with(f"KX{_UNKNOWN_ASSET}-test", expected)

    @pytest.mark.parametrize(
        "pricer,meta_kwargs",
        [
            ("_bs_prob", {"contract_type": "price_above", "strike": 200}),
            ("_bs_below_prob", {"contract_type": "price_below", "strike": 200}),
            (
                "_bs_band_prob",
                {"contract_type": "price_between", "floor": 200, "cap": 220},
            ),
        ],
        ids=["above", "below", "between"],
    )
    async def test_the_default_arm_reads_the_table_not_a_copy_of_its_value(
        self, monkeypatch, pricer, meta_kwargs
    ):
        """The fallback, asserted at the seam AND against a perturbed table.

        Two things defeat a posted-cents assertion here. A 0.01 change in vol
        moves a rung ~0.33c, under the tick's half-cent resolution, so
        `.get(asset, 0.66)` survives every exact-cents test in this file —
        measured. And a literal written back at the SAME value,
        `.get(asset, 0.65)`, changes no output at all while silently decoupling
        the fallback from the table it is supposed to follow.

        The fix for both is to stop comparing outputs and start controlling the
        input. `_DEFAULT_VOL["BTC"]` is read eagerly at each call, so patching
        the table to a sentinel makes the CORRECT code follow it and every
        decoupled variant stay behind. That is resolution-independent, it needs
        no knife-edge fixture sitting within 0.33c of a rounding boundary, and
        it states the invariant directly: the default arm reads this table
        entry, whatever it happens to hold.

        It also kills the value-preserving family — `max(vol, 0.65)`,
        `round(vol, 2)`, `float(vol)` inserted between the read and the call —
        which an assertion against the unperturbed table cannot see.

        The spy calls through to the real pricer so the rest of `update` runs
        on a genuine probability rather than a constant, and takes `**_kw` so a
        new pricer parameter does not break this test for an unrelated reason.
        `seen` is compared as a LIST on purpose: `all(v == x for v in seen)` is
        vacuously true on an empty list, so it would survive the arm calling a
        different pricer entirely.
        """
        # Distinct from every entry in _DEFAULT_VOL, and deliberately NOT a
        # round number: a 2dp sentinel like 0.42 survives `round(vol, 2)`
        # inserted between the read and the call, which is one of the
        # value-preserving transforms this test exists to catch. Measured.
        sentinel = 0.4321987
        monkeypatch.setitem(_DEFAULT_VOL, "BTC", sentinel)
        seen: list[float] = []
        real = getattr(price_feed_module, pricer)

        def spy(*args, **kwargs):
            # vol is the last positional argument in all three pricers.
            seen.append(args[-1])
            return real(*args, **kwargs)

        monkeypatch.setattr(f"sibyl.execution.price_feed.{pricer}", spy)
        client = MagicMock()
        price_service = MagicMock()
        price_service.refresh = AsyncMock(return_value=0)
        price_service.refresh_iv = AsyncMock(return_value=None)
        price_service.refresh_options_summaries = AsyncMock(return_value=None)
        registry = MagicMock()
        feed = PaperPriceFeed(client, price_service, registry)
        monkeypatch.setattr("sibyl.execution.price_feed.time_to_expiry_days", lambda e, a: 1.0)
        registry.parse_contract.return_value = _make_metadata(asset=_UNKNOWN_ASSET, **meta_kwargs)
        price_service.get_prices.return_value = _make_price_df(210.0)

        await feed.update([f"KX{_UNKNOWN_ASSET}-test"])

        assert seen == [sentinel], (
            f"the default arm priced {_UNKNOWN_ASSET!r} at {seen!r} while the table's "
            f"BTC entry was patched to {sentinel!r}. The fallback is not reading the "
            f"table — a literal has been written back into the `.get` default, or the "
            f"value is being transformed between the read and the pricer."
        )

    async def test_eth_is_priced_at_eth_vol(self, monkeypatch, ladder):
        posted = await _post_ladder(monkeypatch, ladder, self.SPOT, self.TTE_DAYS)

        assert posted[self.ATM] == 56, (
            f"ETH's ATM band posted {posted[self.ATM]}c (59c is BTC's vol)"
        )
        mismatched = {
            m["ticker"]: (
                posted[m["ticker"]],
                _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS, _ETH_VOL)),
            )
            for m in ladder
            if posted[m["ticker"]] != _tick(_oracle_prob(m, self.SPOT, _ONE_HOUR_YEARS, _ETH_VOL))
        }
        assert mismatched == {}, f"(posted, expected at vol {_ETH_VOL}) per rung: {mismatched}"
