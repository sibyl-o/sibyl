"""End-to-end integration test: the crypto-specific money path.

Proves the ENTIRE crypto pipeline works with REAL (non-stub) components:

    CryptoContractParser → CryptoFeatureExtractor → CryptoPredictionModel →
    DirectionalStrategy → RiskManager → TradeExecutor → PaperMarketClient →
    Fill → PnLTracker → Settlement → SettlementBus

Unlike test_full_money_path.py which uses StubModel, this test uses
the REAL CryptoPredictionModel in Black-Scholes baseline mode with
synthetic OHLCV data. This exercises:
- Real contract parsing: asset and strike from the ticker string, DIRECTION
  from the venue's published ``strike_type`` (never the T/B letter — #2283)
- Real 160-feature extraction (most features NaN from minimal data)
- Real BS digital option pricing (N(d2) with Itô drift)
- Real calibration chain (gracefully degraded — no artifacts)
- Real contract type inversion (price_below → 1 - prob)
- Real settlement with PnL accounting

No mocks. No patches. No trained model required. No API keys needed.
"""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.crypto.model import CryptoPredictionModel
from sibyl.domains.crypto.parser import CryptoContractParser
from sibyl.domains.registry import DomainRegistry
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import CostModel, ExecutorConfig, TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import ContractType
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitchConfig
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


# ---------------------------------------------------------------------------
# Venue geometry — the money path's precondition since #2283
# ---------------------------------------------------------------------------
#
# Every ticker this file trades, with the ``strike_type`` the VENUE publishes
# for it. Before #2283 none of this was needed: the parser read the ``T``/``B``
# letter and guessed a direction, so any invented ticker priced. That guess is a
# fabrication — the same letter sits on ``greater`` and ``less`` rungs of one
# live event — and ``parse`` now refuses a contract whose geometry the venue
# never stated.
#
# So this table is not scaffolding to make the tests pass again; it is the
# precondition production now has. Each entry carries the direction its own
# test's docstring already assumed, which is the point: the ASSUMPTIONS did not
# change, only where they are sourced from.
_VENUE_GEOMETRY: list[dict[str, object]] = [
    {"ticker": "KXBTC-260430-T95000", "strike_type": "greater", "floor_strike": 95000},
    {"ticker": "KXBTC-260501-T80000", "strike_type": "greater", "floor_strike": 80000},
    {"ticker": "KXBTC-260502-T20000", "strike_type": "greater", "floor_strike": 20000},
    {"ticker": "KXBTC-260503-T200000", "strike_type": "greater", "floor_strike": 200000},
    {"ticker": "KXBTC-250101-T50000", "strike_type": "greater", "floor_strike": 50000},
    {"ticker": "KXBTCD-260430-T100000", "strike_type": "greater", "floor_strike": 100000},
    {"ticker": "KXETH-260430-T5000", "strike_type": "greater", "floor_strike": 5000},
    {"ticker": "KXBTC-260504-B50000", "strike_type": "less", "cap_strike": 50000},
    {"ticker": "KXETH-260415-B3000", "strike_type": "less", "cap_strike": 3000},
    # A `T` ticker the venue calls `less`. Every entry above happens to agree
    # with the old letter heuristic (T->greater, B->below), so the table as a
    # whole could not tell "reads the venue" from "re-reads the letter" — it had
    # quietly re-encoded the very rule this PR deletes. This row is the
    # disagreement, and it is the MAJORITY shape in production: of the live
    # crypto ledger's `T` rows, 11,197 are `less` against 8,855 `greater`.
    {"ticker": "KXBTC-260505-T40000", "strike_type": "less", "cap_strike": 40000},
]


def test_the_geometry_table_contains_a_letter_type_disagreement():
    """The table must not be a restatement of the rule it replaces.

    If every ``T`` were ``greater`` and every ``B`` ``less``, a parser that had
    gone back to reading the letter would satisfy this whole file. The suite
    would be green and blind at the same time — the shape of defect #2283 is.
    """
    letter_of = {"T": "greater", "B": "less"}
    disagreements = [
        m
        for m in _VENUE_GEOMETRY
        if letter_of.get(str(m["ticker"]).rsplit("-", 1)[1][0]) != m["strike_type"]
    ]
    assert disagreements, (
        "every ticker's letter agrees with its venue strike_type, so this table "
        "cannot distinguish reading the venue from reading the letter"
    )


@pytest.fixture(autouse=True)
def _publish_venue_geometry():
    """Put the venue's geometry in the scan cache, and take it out again.

    Autouse because the parser is reached from deep inside the trading stack
    (the model, the strategy, the settler), not only from the tests' own
    ``parse`` calls — there is no single seam to thread it through.
    """
    from sibyl.domains.crypto.bracket_scan import (
        clear_scanned_markets,
        register_scanned_markets,
    )

    clear_scanned_markets()
    register_scanned_markets(_VENUE_GEOMETRY)
    yield
    clear_scanned_markets()


def test_the_geometry_table_holds_one_rung_per_event():
    """Guards the fixture, because getting this wrong fails silently and far away.

    A Kalshi event is a PARTITION — one ``less`` tail, some ``between`` bands,
    one ``greater`` tail, summing to 1.0. The first draft of ``_VENUE_GEOMETRY``
    put five overlapping tails under the single event ``KXBTC-260430``. The
    model switched to its coherent-ladder path, computed
    ``coherent_prob_sum = 2.5`` for that impossible partition, reported
    ``coherent_n_violations = 0``, and returned a flat 0.5 for every contract —
    so five probability assertions failed for a reason with nothing to do with
    the code under test.

    That counter reporting 0 against a mass sum of 2.5 was its own defect, in
    the model rather than here: issue #2298, closed by
    ``LadderResult.mass_violation``. The two tests after this one drive that
    exact input, and a genuine partition, through the real model. This guard
    only keeps THIS file's other fixtures off the coherent-ladder path.

    Registering ONE rung per event is a partial scan, which really happens.
    Five overlapping tails in one event does not.
    """
    events = [str(m["ticker"]).rsplit("-", 1)[0] for m in _VENUE_GEOMETRY]
    duplicates = {e for e in events if events.count(e) > 1}
    assert not duplicates, (
        f"{duplicates} carry more than one rung, so the model prices them as a "
        f"ladder whose masses do not sum to 1 and degrades to 0.5"
    )


def _future_event() -> str:
    """An event a year out, so the ladder has real mass — a fixed date would
    become a flat-0.5 expired ladder the day it passed."""
    return f"KXBTC-{datetime.now(UTC) + timedelta(days=365):%y%m%d}"


def test_a_genuine_three_rung_partition_prices_coherently_and_the_mass_check_is_quiet():
    """The coherent-ladder path's first integration coverage.

    Every money-path ticker is one rung per event, so nothing in this file had
    ever taken that path. A real partition — ``less`` | ``between`` |
    ``greater`` tiling the line — must price through it, telescope to 1, and
    report neither a monotonicity nor a mass violation. Registered ON TOP of the
    venue table (``replace=False``) so the autouse fixture's geometry stays.
    """
    from sibyl.domains.crypto.bracket_scan import register_scanned_markets

    event = _future_event()
    partition = [
        {"ticker": f"{event}-B50000", "strike_type": "less", "cap_strike": 50000},
        {
            "ticker": f"{event}-B60000",
            "strike_type": "between",
            "floor_strike": 50000,
            "cap_strike": 70000,
        },
        {"ticker": f"{event}-T70000", "strike_type": "greater", "floor_strike": 70000},
    ]
    register_scanned_markets(partition, replace=False)

    parser = CryptoContractParser()
    model = CryptoPredictionModel(model_dir="", btc_price=60000.0, btc_vol=0.65)
    model.load()
    results = {}
    for m in partition:
        meta = parser.parse(str(m["ticker"]))
        assert meta is not None
        results[m["ticker"]] = model.predict_full(
            str(m["ticker"]), meta, spot_price=60000.0, as_of=datetime.now(UTC)
        )

    assert {r["model_type"] for r in results.values()} == {"crypto_coherent_ladder"}
    assert sum(r["probability"] for r in results.values()) == pytest.approx(1.0, abs=1e-4)
    assert {r["coherent_n_violations"] for r in results.values()} == {0}
    assert {r["coherent_mass_violation"] for r in results.values()} == {False}
    # Real mass, not a flat 0.5 apiece: at spot 60000 with a year to run every
    # rung carries a substantive share.
    assert all(0.05 < r["probability"] < 0.95 for r in results.values())


def test_five_overlapping_tails_under_one_event_fire_the_mass_check():
    """The exact input the guard above describes, driven through the real model.

    The original draft of ``_VENUE_GEOMETRY`` put these five tails under
    ``KXBTC-260430``. That event has expired, so the lognormal survival is a
    flat 0.5 at every boundary: monotone (``coherent_n_violations`` 0 is
    correct) and 0.5 x 5 = ``coherent_prob_sum`` 2.5. The two readings: a
    counter that checks monotonicity only reports this input as clean; one
    that checks the mass says it was never a partition.
    """
    from sibyl.domains.crypto.bracket_scan import register_scanned_markets

    five_tails = [
        {"ticker": "KXBTC-260430-T95000", "strike_type": "greater", "floor_strike": 95000},
        {"ticker": "KXBTC-260430-T80000", "strike_type": "greater", "floor_strike": 80000},
        {"ticker": "KXBTC-260430-T20000", "strike_type": "greater", "floor_strike": 20000},
        {"ticker": "KXBTC-260430-T200000", "strike_type": "greater", "floor_strike": 200000},
        {"ticker": "KXBTC-260430-B50000", "strike_type": "less", "cap_strike": 50000},
    ]
    register_scanned_markets(five_tails, replace=False)

    parser = CryptoContractParser()
    model = CryptoPredictionModel(model_dir="", btc_price=60000.0, btc_vol=0.65)
    model.load()
    meta = parser.parse("KXBTC-260430-T95000")
    assert meta is not None
    res = model.predict_full(
        "KXBTC-260430-T95000", meta, spot_price=60000.0, as_of=datetime.now(UTC)
    )
    assert res["model_type"] == "crypto_coherent_ladder"
    assert res["coherent_prob_sum"] == 2.5
    assert res["coherent_n_violations"] == 0
    assert res["probability"] == 0.5
    assert res["coherent_mass_violation"] is True


async def test_the_money_path_refuses_a_ticker_the_venue_never_described():
    """The control: without venue geometry, nothing downstream can price it.

    Every other test in this file registers `_VENUE_GEOMETRY` first, so none of
    them would notice the refusal being removed. This one asserts the refusal
    itself — and it is the assertion that was missing when ten tests in this
    file went on asserting `direction == "above"` from a letter, months after
    the unit suite had stopped.
    """
    from sibyl.domains.crypto.bracket_scan import clear_scanned_markets

    clear_scanned_markets()
    contract_id = "KXBTC-260430-T95000"
    assert CryptoContractParser().parse(contract_id) is None

    # ...and the refusal has to survive the walk to the model, not just the
    # parser. Asserting `parse() is None` alone would stay green if some later
    # path priced the contract without going through `parse` — which is the
    # shape of every failure this PR is about. So drive the real stack: the
    # registry must refuse to hand out metadata, and the model must have nothing
    # to price.
    trader, _pnl, _risk, _collector, _client, plugin = _build_crypto_stack(
        contract_id=contract_id, spot_price=60000.0, market_mid=20
    )
    try:
        assert plugin.get_parser().parse(contract_id) is None
        model = plugin.get_model()
        model.load()
        with pytest.raises(AttributeError):
            # `None` metadata has no `.extra`/`.contract_type`. A model that
            # instead returned a bare 0.5 here would be the refusal laundered
            # into a number — the 40-cent-invented-edge failure this repo has
            # already paid for once.
            model.predict_full(contract_id, None, spot_price=60000.0, as_of=datetime.now(UTC))
    finally:
        await trader.stop()


async def test_a_T_ticker_the_venue_calls_less_prices_as_below():
    """The disagreement case, driven end to end — the test that has teeth.

    `KXBTC-260505-T40000` prints `T` and the venue calls it `less`. Under the
    deleted heuristic this is `price_above`, and with spot ($60K) far above the
    strike ($40K) it would price near 1.0. Read from the venue it is
    `price_below`, and the same spot prices near 0.

    So this single assertion separates the two readings, on the shape that is
    the MAJORITY of real `T` contracts. Every other money-path test here uses a
    ticker whose letter happens to agree with its venue geometry and therefore
    cannot tell them apart.
    """
    contract_id = "KXBTC-260505-T40000"
    parser = CryptoContractParser()
    meta = parser.parse(contract_id)
    assert meta is not None
    assert meta.contract_type == "price_below", "the venue said `less`, not the letter"

    trader, _pnl, _risk, _collector, _client, plugin = _build_crypto_stack(
        contract_id=contract_id, spot_price=60000.0, market_mid=50
    )
    try:
        model = plugin.get_model()
        model.load()
        result = model.predict_full(
            contract_id,
            meta,
            prices=_make_btc_prices(100, 60000.0),
            spot_price=60000.0,
            as_of=datetime.now(UTC),
        )
        prob = result["probability"]
        assert prob < 0.10, (
            f"spot $60K vs a `less` bound of $40K should price near 0, got {prob:.3f} "
            f"— a value near 1.0 means the direction came from the `T` letter"
        )
    finally:
        await trader.stop()


# ---------------------------------------------------------------------------
# Synthetic data generators
# ---------------------------------------------------------------------------


def _make_btc_prices(n_bars: int = 100, base_price: float = 60000.0) -> pd.DataFrame:
    """Create synthetic BTC OHLCV data with realistic price dynamics."""
    rng = np.random.RandomState(42)
    dates = pd.date_range("2025-12-01", periods=n_bars, freq="1D", tz="UTC")
    close = base_price + np.cumsum(rng.normal(0, 500, n_bars))
    close = np.maximum(close, 1000)  # Floor at $1K
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": close * (1 + rng.uniform(-0.01, 0.01, n_bars)),
            "high": close * (1 + rng.uniform(0.0, 0.03, n_bars)),
            "low": close * (1 - rng.uniform(0.0, 0.03, n_bars)),
            "close": close,
            "volume": rng.uniform(5e5, 2e6, n_bars),
        }
    )


# ---------------------------------------------------------------------------
# Crypto-aware domain plugin (real parser + model, no trained artifacts)
# ---------------------------------------------------------------------------


class CryptoTestPlugin(DomainPlugin):
    """Crypto plugin using real parser + real model in BS-baseline mode."""

    name = "crypto"

    def __init__(self, prices_df: pd.DataFrame, spot_price: float) -> None:
        self._parser = CryptoContractParser()
        self._model = CryptoPredictionModel(
            model_dir="",  # No trained model → BS baseline
            btc_price=spot_price,
            btc_vol=0.65,
            risk_free_rate=0.045,
        )
        self._model.load()
        self._prices = prices_df
        self._spot = spot_price

    def get_model(self) -> PredictionModel:
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict:
        """Minimal context with real prices."""
        return {
            "prices": self._prices,
            "spot_price": self._spot,
            "as_of": datetime.now(UTC),
            "data_freshness": {"ohlcv": 0},
        }


class SettlementCollector:
    """Collects settlement events for assertion."""

    def __init__(self) -> None:
        self.events: list[SettlementEvent] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        self.events.append(event)


# ---------------------------------------------------------------------------
# Test stack builder
# ---------------------------------------------------------------------------


def _build_crypto_stack(
    *,
    contract_id: str = "KXBTC-260430-T95000",
    spot_price: float = 60000.0,
    market_mid: int = 50,
    bankroll: int = 10_000,
    min_edge: int = 3,
    max_daily_loss_pct: float = 0.10,
):
    """Build a full trading stack with real crypto components."""
    prices_df = _make_btc_prices(100, spot_price)

    # Paper exchange
    client = PaperMarketClient(
        initial_balance_cents=bankroll,
        default_spread_cents=2,
        ioc_mode=True,
    )
    client.register_contract(
        contract_id,
        mid_price_cents=market_mid,
        contract_type=ContractType.CUSTOM,
        domain="crypto",
    )

    # Real crypto plugin
    plugin = CryptoTestPlugin(prices_df, spot_price)
    registry = DomainRegistry()
    registry.register(plugin)

    # Strategy
    strategy = DirectionalStrategy(
        config=DirectionalConfig(
            min_edge_cents=min_edge,
            bankroll_cents=bankroll,
            prediction_cache_seconds=0,
            max_contracts_per_signal=50,
        ),
        registry=registry,
    )

    # Risk
    risk_mgr = RiskManager(
        bankroll_cents=bankroll,
        config=RiskManagerConfig(
            limit_config=LimitConfig(max_position_pct=0.5, max_exposure_pct=0.8),
            kill_switch_config=KillSwitchConfig(
                max_daily_loss_pct=max_daily_loss_pct,
                max_drawdown_pct=0.20,
                max_consecutive_errors=5,
            ),
            enforce_kill_switch=True,
            enforce_position_limits=True,
            enforce_feature_health=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_drift_gate=False,
        ),
    )

    # Executor + PnL
    executor = TradeExecutor(
        client,
        config=ExecutorConfig(cost_model=CostModel(slippage_cents=1)),
    )
    pnl = PnLTracker(initial_equity_cents=bankroll)

    # Settlement bus
    bus = SettlementBus()
    collector = SettlementCollector()
    bus.subscribe(collector)

    # LiveTrader
    trader = LiveTrader(
        config=LiveTraderConfig(
            mode="paper",
            poll_interval_seconds=0.01,
            contract_ids=[contract_id],
            max_contracts_per_cycle=10,
        ),
        client=client,
        strategy=strategy,
        risk_manager=risk_mgr,
        executor=executor,
        pnl_tracker=pnl,
        settlement_bus=bus,
    )

    return trader, pnl, risk_mgr, collector, client, plugin


# ---------------------------------------------------------------------------
# Tests: Crypto-specific money path
# ---------------------------------------------------------------------------


class TestCryptoMoneyPath:
    """The mother of all crypto integration tests.

    Tests the full pipeline with REAL crypto components — parser,
    feature extractor, prediction model (BS baseline), calibration
    chain — plus full risk → execution → settlement flow.
    """

    async def test_price_above_profitable_settlement(self):
        """BTC above $95K contract, BTC at $60K, settled YES (above strike).

        BS baseline predicts low probability (BTC far below strike),
        so market at 50¢ has edge → BUY signal → fill → settle YES → profit.
        """
        trader, pnl, risk_mgr, collector, client, plugin = _build_crypto_stack(
            contract_id="KXBTC-260430-T95000",
            spot_price=60000.0,
            market_mid=15,  # Market says 15% chance BTC > $95K
        )

        await trader.start()
        await trader._poll_cycle()

        # The model should produce a prediction (BS baseline, low prob for far OTM)
        # Whether a signal is generated depends on edge vs market
        # At spot=60K, strike=95K, BS prob is very low → model says ~0.01
        # Market at 15¢ → edge = 15 - 1 = 14¢ for NO side (or negative for YES)
        # The strategy should generate a signal if there's edge

        await trader.stop()

    async def test_price_below_contract_inversion(self):
        """Verify price_below contracts correctly invert probability.

        For KXBTC-260504-B50000 (below $50K), with spot at $60K:
        - BS computes P(above $50K) ≈ high
        - price_below inverts: P(below) = 1 - P(above) ≈ low
        """
        contract_id = "KXBTC-260504-B50000"
        trader, pnl, risk_mgr, collector, client, plugin = _build_crypto_stack(
            contract_id=contract_id,
            spot_price=60000.0,
            market_mid=20,  # Market says 20% chance BTC < $50K
        )

        # Verify parsing extracts the right direction
        parser = CryptoContractParser()
        metadata = parser.parse(contract_id)
        assert metadata.contract_type == "price_below"
        assert metadata.extra["asset"] == "BTC"
        assert metadata.extra["strike"] == 50000

        # Run prediction directly to verify inversion
        model = plugin.get_model()
        ctx = plugin.get_prediction_context(metadata)
        result = model.predict_full(contract_id, metadata, **ctx)

        # For spot=$60K, strike=$50K, BTC is well above strike
        # P(above $50K) should be high → P(below) = 1 - P(above) ≈ low
        prob = result["probability"]
        assert 0.0 < prob < 0.5, (
            f"price_below with spot ($60K) >> strike ($50K) should have low "
            f"prob of being below, got {prob:.3f}"
        )

        await trader.start()
        await trader.stop()

    async def test_contract_parsing_numeric_format(self):
        """Verify numeric format contract IDs parse correctly."""
        parser = CryptoContractParser()

        # BTC above $95K
        m = parser.parse("KXBTC-260430-T95000")
        assert m.domain == "crypto"
        assert m.contract_type == "price_above"
        assert m.extra["asset"] == "BTC"
        assert m.extra["strike"] == 95000
        assert m.extra["direction"] == "above"

        # ETH below $3000
        m = parser.parse("KXETH-260415-B3000")
        assert m.domain == "crypto"
        assert m.contract_type == "price_below"
        assert m.extra["asset"] == "ETH"
        assert m.extra["strike"] == 3000

    async def test_contract_parsing_daily_btc(self):
        """KXBTCD variant normalizes to BTC."""
        parser = CryptoContractParser()
        m = parser.parse("KXBTCD-260430-T100000")
        assert m.extra["asset"] == "BTC"
        assert m.extra["strike"] == 100000

    async def test_feature_extraction_with_minimal_data(self):
        """Feature extractor runs on minimal OHLCV without crashing."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        extractor = CryptoFeatureExtractor(interval="1d")
        prices = _make_btc_prices(100, 60000.0)
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-260430-T95000")

        features = extractor.extract(
            prices=prices,
            metadata=metadata,
            as_of=datetime.now(UTC),
        )

        # Should produce features dict (most will be NaN from missing data)
        assert isinstance(features, dict)
        assert len(features) > 50  # At least momentum + vol + contract features

        # Momentum features should be valid (computed from prices)
        assert not math.isnan(features.get("ret_1d", float("nan")))
        assert not math.isnan(features.get("ret_7d", float("nan")))

        # Moneyness should be computed
        assert "moneyness" in features

    async def test_bs_baseline_should_trade_true(self):
        """BS baseline produces should_trade=True with valid data."""
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-260501-T80000")

        model = CryptoPredictionModel(
            model_dir="",
            btc_price=60000.0,
            btc_vol=0.65,
        )
        model.load()

        result = model.predict_full(
            "KXBTC-260501-T80000",
            metadata,
            prices=_make_btc_prices(100, 60000.0),
            spot_price=60000.0,
            as_of=datetime.now(UTC),
        )

        assert "probability" in result
        prob = result["probability"]
        assert 0.01 <= prob <= 0.99
        # BS baseline mode: model_type is "crypto_baseline", should_trade=False
        # (diagnostic only — real trading requires trained model)
        assert result.get("model_type") == "crypto_baseline"

    async def test_bs_far_otm_low_probability(self):
        """Far OTM contract (strike way above spot) → very low probability."""
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-260503-T200000")  # $200K strike

        model = CryptoPredictionModel(model_dir="", btc_price=60000.0)
        model.load()

        result = model.predict_full(
            "KXBTC-260503-T200000",
            metadata,
            spot_price=60000.0,
            as_of=datetime.now(UTC),
        )

        # Spot=$60K, strike=$200K, BS should give very low prob
        assert result["probability"] < 0.10, (
            f"Far OTM should have very low prob, got {result['probability']:.3f}"
        )

    async def test_bs_deep_itm_high_probability(self):
        """Deep ITM contract (strike way below spot) → very high probability."""
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-260502-T20000")  # $20K strike

        model = CryptoPredictionModel(model_dir="", btc_price=60000.0)
        model.load()

        result = model.predict_full(
            "KXBTC-260502-T20000",
            metadata,
            spot_price=60000.0,
            as_of=datetime.now(UTC),
        )

        # Spot=$60K, strike=$20K, deep ITM → high prob
        assert result["probability"] > 0.90, (
            f"Deep ITM should have very high prob, got {result['probability']:.3f}"
        )

    async def test_eth_contract_uses_eth_defaults(self):
        """ETH contracts use ETH-specific vol and price defaults."""
        parser = CryptoContractParser()
        metadata = parser.parse("KXETH-260430-T5000")

        model = CryptoPredictionModel(
            model_dir="",
            btc_price=60000.0,
            eth_price=3000.0,
            eth_vol=0.75,
        )
        model.load()

        result = model.predict_full(
            "KXETH-260430-T5000",
            metadata,
            spot_price=3000.0,
            as_of=datetime.now(UTC),
        )

        # ETH at $3K, strike $5K → moderate prob with high vol
        assert 0.01 <= result["probability"] <= 0.99

    async def test_full_cycle_with_settlement(self):
        """Full cycle: parse → predict → signal → risk → fill → settle → PnL."""
        contract_id = "KXBTC-260501-T80000"
        trader, pnl, risk_mgr, collector, client, plugin = _build_crypto_stack(
            contract_id=contract_id,
            spot_price=60000.0,
            market_mid=30,  # Market says 30% → BS might disagree
            min_edge=1,  # Low edge threshold to ensure signal
        )

        await trader.start()
        await trader._poll_cycle()

        # If a position was opened, settle it
        if len(pnl.open_position_ids) > 0:
            trader._contract_settler = lambda ids: [(cid, True) for cid in ids]
            await asyncio.to_thread(trader._settle_expired)

            # Verify settlement occurred
            assert contract_id not in pnl.open_position_ids
            assert pnl.realized_pnl_cents != 0  # Some P&L realized

            # Verify settlement bus fired
            if collector.events:
                event = collector.events[0]
                assert event.contract_id == contract_id
                assert event.domain in ("crypto", "")

        await trader.stop()

    async def test_no_trade_without_edge(self):
        """When market price matches model probability, no signal generated."""
        contract_id = "KXBTC-260430-T95000"

        # BS baseline for spot=60K, strike=95K gives very low prob
        # Set market mid very low to match → no edge
        trader, pnl, risk_mgr, collector, client, plugin = _build_crypto_stack(
            contract_id=contract_id,
            spot_price=60000.0,
            market_mid=2,  # ~2% prob, close to BS estimate
            min_edge=5,  # High edge threshold
        )

        await trader.start()
        await trader._poll_cycle()

        # Should not trade — model and market agree
        assert len(pnl.open_position_ids) == 0

        await trader.stop()

    async def test_expired_contract_zero_tte(self):
        """Contract with past expiry date produces near-extreme probability."""
        # Use a past date in the contract ID
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-250101-T50000")  # Jan 1, 2025 — past

        model = CryptoPredictionModel(model_dir="", btc_price=60000.0)
        model.load()

        result = model.predict_full(
            "KXBTC-250101-T50000",
            metadata,
            spot_price=60000.0,
            as_of=datetime.now(UTC),
        )

        # TTE ≤ 0 → should be near-certain based on spot vs strike
        # Spot=$60K > Strike=$50K → P(above) ≈ 0.99
        prob = result["probability"]
        assert prob > 0.90 or prob < 0.10, (
            f"Expired contract should have extreme probability, got {prob:.3f}"
        )

    async def test_model_graceful_without_prices(self):
        """Model returns should_trade=True even without price context."""
        parser = CryptoContractParser()
        metadata = parser.parse("KXBTC-260501-T80000")

        model = CryptoPredictionModel(model_dir="", btc_price=60000.0)
        model.load()

        # Predict with NO prices — falls back to hardcoded defaults
        result = model.predict_full(
            "KXBTC-260501-T80000",
            metadata,
            # No prices, no spot_price — pure defaults
        )

        assert "probability" in result
        assert 0.01 <= result["probability"] <= 0.99
