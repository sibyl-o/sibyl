"""A refused contract the book HOLDS is closed in full, and records nothing (#2593/#2594).

The fail-closed gate makes the economics model refuse KXCPI ``-T`` (a month-over-month
strike priced by year-over-year paths) and every KXFEDDECISION code. Before this change
``DirectionalStrategy.on_market_data`` returned ``[]`` on a refusal BEFORE ``_check_exit``,
so the two open KXCPI-26OCT positions on gmk (YES 50 on T0.1, YES 40 on T0.2) were trapped
until the venue settled them. The operator ordered them closed (dro, 2026-10-18).

The close is one complement-side exit for the held quantity, priced to take, through the
normal risk ladder and paper fill. It is not a prediction, so it must reach none of the
places a probability is recorded: no ``alpha_event_ledger`` row, no signal-registry entry
(the settlement bus reads ``model_prob`` from it), no tournament rec.

Harness: the REAL economics plugin and model (``models/economics_bayesian_v3``), a real
``DirectionalStrategy``, ``RiskManager``, ``TradeExecutor`` and ``PaperMarketClient``, and
``LiveTrader._handle_market_data``. The alpha ledger is an ``AlphaEventLedger`` on a
capturing db, with its ``record_prediction`` counted. No database, no network.

LiquidityGate: exits of refused contracts are NOT exempted. A spread between 8% and 15%
scales the exit down and the remainder exits on later cycles; above 15% it is blocked and
retried every cycle (the liquidity layer is excluded from the rejection cache).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import sibyl.trading.signal as signal_mod
from sibyl.domains.economics import model as model_mod
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.markets.base import Position, Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.drift_gate import DriftGateResult
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.risk.tail_risk import CVaRCheckResult
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.signal import Signal

from ..domains.economics.test_fail_closed_2593_2594 import _registry_with_economics
from ..pg_seal import seal_database
from .test_weather_baseline_aliveness import _CapturingDb

# getattr, so this file still COLLECTS on a tree without them and each test fails on
# its own assertion (red-first evidence), not on an ImportError.
REFUSED_FLATTEN_KEY: str = getattr(signal_mod, "REFUSED_FLATTEN_KEY", "refused_flatten")
is_refused_flatten: Any = getattr(
    signal_mod,
    "is_refused_flatten",
    lambda s: bool((s.metadata or {}).get("refused_flatten")),
)

CPI_T01 = "KXCPI-26OCT-T0.1"
CPI_T02 = "KXCPI-26OCT-T0.2"
FED_H0 = "KXFEDDECISION-26OCT-H0"
GDP = "KXGDP-26OCT30-T2.0"
MODEL_ID = "economics_bayesian_v3"


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    seal = seal_database(monkeypatch)
    yield seal
    assert seal.reached_libpq == 0


@pytest.fixture(autouse=True)
def _fresh_refusal_log():
    model_mod._REFUSAL_LOGGED.clear()
    yield
    model_mod._REFUSAL_LOGGED.clear()


class _Book:
    """A paper economics book: the real strategy, ladder, executor and paper client."""

    def __init__(
        self,
        tmp_path: Path,
        held: list[Position],
        *,
        quotes: dict[str, tuple[int, int]] | None = None,
        conservative_fill: bool = False,
        cvar_gate: Any = None,
        drift_gate: Any = None,
    ) -> None:
        self.reg, self.plugin = _registry_with_economics()
        self.strategy = DirectionalStrategy(
            config=DirectionalConfig(use_meta_labeling=False, prediction_cache_seconds=1800),
            registry=self.reg,
        )
        self.client = PaperMarketClient(
            initial_balance_cents=1_000_000,
            conservative_fill=conservative_fill,
            ioc_mode=not conservative_fill,
        )
        quotes = quotes or {}
        for cid in (CPI_T01, CPI_T02, FED_H0, GDP):
            self.client.register_contract(cid, mid_price_cents=50, domain="economics")
            bid, ask = quotes.get(cid, (84, 88))
            self.client.update_quote(cid, bid, ask)
        self.client.sync_positions_from_local(held)

        self.placed: list[tuple[str, str, int, int]] = []
        place = self.client.place_order

        async def spy(order):
            self.placed.append(
                (order.contract_id, order.side.value, order.quantity, order.price_cents)
            )
            return await place(order)

        self.client.place_order = spy  # type: ignore[method-assign]

        self.risk = RiskManager(
            bankroll_cents=1_000_000,
            config=RiskManagerConfig(enforce_feature_health=False),
            cvar_gate=cvar_gate,
            drift_gate=drift_gate,
        )
        self.layers: list[tuple[str, str, int, bool]] = []
        check = self.risk.check_signal

        def check_spy(signal, *a, **k):
            result = check(signal, *a, **k)
            self.layers.append(
                (signal.contract_id, result.layer, result.signal.quantity, result.approved)
            )
            return result

        self.risk.check_signal = check_spy  # type: ignore[method-assign]

        self.trader = LiveTrader(
            config=LiveTraderConfig(
                mode="paper",
                contract_ids=[CPI_T01, CPI_T02, FED_H0, GDP],
                poll_interval_seconds=0.01,
                checkpoint_path=str(tmp_path / "paper_economics_state.json"),
                production_model_id=MODEL_ID,
            ),
            client=self.client,
            strategy=self.strategy,
            risk_manager=self.risk,
            executor=TradeExecutor(self.client),
            pnl_tracker=PnLTracker(initial_equity_cents=1_000_000),
        )
        self.trader._cycle_signals = []  # what _poll_cycle sets at a cycle's start
        self.db = _CapturingDb()
        self.trader._alpha_ledger = AlphaEventLedger(db=self.db)
        # identity resolved without the model registry (pg backend, sealed here)
        self.trader._alpha_model_cache[MODEL_ID] = (3, "models/economics_bayesian_v3")
        self.recorded: list[Signal] = []
        record = self.trader._alpha_ledger.record_prediction

        def record_spy(signal, **kwargs):
            self.recorded.append(signal)
            return record(signal, **kwargs)

        self.trader._alpha_ledger.record_prediction = record_spy  # type: ignore[method-assign]

    def tick(self, cid: str) -> None:
        async def go() -> None:
            await self.trader._handle_market_data(
                cid,
                await self.client.get_market_data(cid),
                await self.client.get_orderbook(cid),
                positions=await self.client.get_positions(),
            )

        asyncio.run(go())

    def held(self, cid: str) -> tuple[str, int] | None:
        pos = self.client._positions.get(cid)
        if pos is None or pos.quantity <= 0:
            return None
        return pos.side.value, pos.quantity

    def fills(self, cid: str) -> list[tuple[str, int, int]]:
        return [
            (f.side.value, f.quantity, f.price_cents)
            for f in self.client._fills
            if f.contract_id == cid
        ]


def _yes(cid: str, qty: int, entry: int) -> Position:
    return Position(
        contract_id=cid, side=Side.YES, quantity=qty, avg_entry_cents=entry, domain="economics"
    )


def _no(cid: str, qty: int, entry: int) -> Position:
    return Position(
        contract_id=cid, side=Side.NO, quantity=qty, avg_entry_cents=entry, domain="economics"
    )


# -- the red test --------------------------------------------------------------------


def test_a_held_refused_contract_exits_in_full_and_writes_no_alpha_row(tmp_path):
    """gmk's KXCPI-26OCT-T0.1: YES 50 @80, the model refuses it. One NO 50 exit, priced at
    100 - bid, fills on the paper book; the position is gone; no alpha row; no registry
    entry. On 4f10ea71e nothing was emitted and the position stayed."""
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)])

    book.tick(CPI_T01)

    assert book.placed == [(CPI_T01, "no", 50, 16)]
    assert book.fills(CPI_T01) == [("no", 50, 16)]
    assert book.held(CPI_T01) is None
    assert book.recorded == []
    assert book.db.inserts == []
    assert CPI_T01 not in book.trader._signal_registry
    assert [(c, layer, approved) for c, layer, _q, approved in book.layers] == [
        (CPI_T01, "all_passed", True)
    ]


def test_the_strategy_emits_one_tagged_exit_with_no_declared_probability():
    reg, _ = _registry_with_economics()
    strat = DirectionalStrategy(config=DirectionalConfig(use_meta_labeling=False), registry=reg)
    client = PaperMarketClient()
    client.register_contract(CPI_T01, domain="economics")
    client.update_quote(CPI_T01, 84, 88)

    async def go() -> list[Signal]:
        return await strat.on_market_data(
            CPI_T01,
            await client.get_market_data(CPI_T01),
            await client.get_orderbook(CPI_T01),
            positions=[_yes(CPI_T01, 50, 80)],
        )

    signals = asyncio.run(go())
    assert len(signals) == 1
    (sig,) = signals
    assert (sig.contract_id, sig.side, sig.quantity, sig.price_cents) == (CPI_T01, Side.NO, 50, 16)
    # literal: the key is what the gmk verification and any log reader filter on
    assert sig.metadata == {"exit": True, "refused_flatten": "#2593/#2594"}
    assert is_refused_flatten(sig)
    assert "forecast_prob" not in sig.metadata


def test_a_held_no_position_exits_by_buying_yes_at_the_ask(tmp_path):
    book = _Book(tmp_path, [_no(CPI_T01, 30, 20)])
    book.tick(CPI_T01)
    assert book.placed == [(CPI_T01, "yes", 30, 88)]
    assert book.held(CPI_T01) is None
    assert book.recorded == []


def test_both_gmk_positions_close_and_the_fills_sum_to_50_and_40(tmp_path):
    book = _Book(
        tmp_path,
        [_yes(CPI_T01, 50, 80), _yes(CPI_T02, 40, 59)],
        quotes={CPI_T01: (84, 88), CPI_T02: (68, 72)},
    )
    book.tick(CPI_T01)
    book.tick(CPI_T02)
    assert sum(q for _s, q, _p in book.fills(CPI_T01)) == 50
    assert sum(q for _s, q, _p in book.fills(CPI_T02)) == 40
    assert book.fills(CPI_T02) == [("no", 40, 32)]
    assert book.held(CPI_T01) is None and book.held(CPI_T02) is None
    assert book.recorded == [] and book.db.inserts == []


# -- the refusal cache ---------------------------------------------------------------


def test_the_exit_fires_while_the_refusal_is_cached_and_not_after_the_position_is_gone(
    tmp_path,
):
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)])
    built: list[str] = []
    book.plugin.get_prediction_context = lambda m: built.append(m.raw_id) or {}  # type: ignore[method-assign]

    # an evaluation that refuses (and caches the refusal) with nothing held yet
    asyncio.run(
        book.strategy.on_market_data(
            CPI_T01,
            asyncio.run(book.client.get_market_data(CPI_T01)),
            None,
            positions=[],
        )
    )
    assert built == [CPI_T01]
    book.tick(CPI_T01)  # refusal served from the cache: the exit still fires
    assert built == [CPI_T01], "the refusal was rebuilt, not served from the cache"
    assert book.placed == [(CPI_T01, "no", 50, 16)]

    for _ in range(3):
        book.tick(CPI_T01)
    assert CPI_T01 in book.strategy._refused_at  # still cached
    assert book.placed == [(CPI_T01, "no", 50, 16)], "an exit fired with nothing held"


# -- controls --------------------------------------------------------------------------


def test_control_a_refused_contract_with_no_position_emits_nothing(tmp_path):
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)])
    book.tick(FED_H0)
    assert book.placed == []
    assert book.layers == []
    assert book.held(CPI_T01) == ("yes", 50)


def test_control_no_position_at_all_gives_no_signal(tmp_path):
    book = _Book(tmp_path, [])
    book.tick(CPI_T01)
    assert book.placed == [] and book.layers == []


def test_control_a_priced_gdp_position_is_never_flattened(tmp_path, monkeypatch):
    book = _Book(tmp_path, [_yes(GDP, 20, 50)])
    reached: list[str] = []
    real = getattr(book.strategy, "_refused_flatten", None)

    def spy(cid, *a, **k):
        reached.append(cid)
        return real(cid, *a, **k) if real is not None else None

    monkeypatch.setattr(book.strategy, "_refused_flatten", spy, raising=False)
    assert book.strategy._get_prediction(GDP) is not None
    book.tick(GDP)
    # GDP is priced, so the flatten is never reached; whatever the normal path emits
    # (an entry, a normal exit or nothing) is not a refused flatten
    assert reached == []
    assert not any(is_refused_flatten(s) for s in book.recorded)


def test_control_a_failed_prediction_that_is_not_a_refusal_does_not_flatten(tmp_path):
    """Only a refusal closes. A model that raises anything else gives no prediction and,
    as before, no signal: an outage must not dump the book."""
    book = _Book(tmp_path, [_yes(GDP, 20, 50)])

    def boom(*a, **k):
        raise RuntimeError("feature store down")

    book.plugin.get_model().predict_full = boom  # type: ignore[method-assign]
    book.tick(GDP)
    assert book.placed == []
    assert book.held(GDP) == ("yes", 20)


def test_control_the_spy_sees_an_ordinary_exit(tmp_path):
    """The alpha write is LIVE in this harness: the same exit without the tag records."""
    book = _Book(tmp_path, [])
    plain = Signal(
        contract_id=CPI_T01,
        side=Side.NO,
        quantity=50,
        price_cents=16,
        edge_cents=0,
        model_prob=0.5,
        confidence=0.0,
        strategy="directional",
        metadata={"exit": True},
    )
    book.trader._record_alpha_prediction(plain)
    assert len(book.recorded) == 1


def test_no_alpha_row_for_a_tagged_exit_on_any_record_path(tmp_path):
    """The suppression lives in _record_alpha_prediction itself, so the pre-gate and the
    post-approval call sites (tick and cycle chains) are all covered."""
    book = _Book(tmp_path, [])
    tagged = Signal(
        contract_id=CPI_T01,
        side=Side.NO,
        quantity=50,
        price_cents=16,
        edge_cents=0,
        model_prob=0.5,
        confidence=0.0,
        strategy="directional",
        metadata={"exit": True, REFUSED_FLATTEN_KEY: "#2593/#2594"},
    )
    assert book.trader._record_alpha_prediction(tagged) is None
    assert book.recorded == [] and book.db.inserts == []
    assert CPI_T01 not in book.trader._forecast_seen


def test_the_entry_registry_row_survives_the_flatten(tmp_path):
    """The settlement of any remainder reads the ENTRY's registry row, never the exit's
    placeholder probability."""
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)], quotes={CPI_T01: (80, 90)})
    entry = {"model_prob": 0.98, "side": "yes", "price_cents": 74, "quantity": 50}
    book.trader._signal_registry[CPI_T01] = dict(entry)
    book.tick(CPI_T01)
    assert book.fills(CPI_T01), "vacuous: the flatten did not trade"
    assert book.held(CPI_T01) is not None  # a remainder (liquidity scale)
    assert book.trader._signal_registry[CPI_T01] == entry


def test_the_cycle_chain_leaves_the_registry_alone_too(tmp_path):
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)])
    entry = {"model_prob": 0.98, "side": "yes", "price_cents": 74, "quantity": 50}
    book.trader._signal_registry[CPI_T01] = dict(entry)
    flatten = _strategy_signals(
        book.strategy, book.client, CPI_T01, [_yes(CPI_T01, 50, 80)], with_book=True
    )

    async def go() -> None:
        await book.trader._process_cycle_signals(
            flatten, positions=await book.client.get_positions()
        )

    asyncio.run(go())
    assert book.placed == [(CPI_T01, "no", 50, 16)], "vacuous: the cycle chain did not trade"
    assert book.trader._signal_registry[CPI_T01] == entry
    assert book.recorded == []


# -- the strategy seam: what the flatten is and when it is not ------------------------


def _strategy_signals(strat, client, cid, positions, *, with_book=True, md=None):
    async def go() -> list[Signal]:
        return await strat.on_market_data(
            cid,
            md if md is not None else await client.get_market_data(cid),
            await client.get_orderbook(cid) if with_book else None,
            positions=positions,
        )

    return asyncio.run(go())


def _plain_strategy(**cfg):
    reg, _ = _registry_with_economics()
    return DirectionalStrategy(
        config=DirectionalConfig(use_meta_labeling=False, **cfg), registry=reg
    )


def _quoted_client(bid=84, ask=88):
    client = PaperMarketClient()
    client.register_contract(CPI_T01, domain="economics")
    client.update_quote(CPI_T01, bid, ask)
    return client


def test_a_book_with_exits_disabled_does_not_flatten():
    strat = _plain_strategy(enable_exits=False)
    assert _strategy_signals(strat, _quoted_client(), CPI_T01, [_yes(CPI_T01, 50, 80)]) == []


def test_a_zero_quantity_row_is_not_a_holding():
    strat = _plain_strategy()
    assert _strategy_signals(strat, _quoted_client(), CPI_T01, [_yes(CPI_T01, 0, 80)]) == []


def test_a_non_binary_holding_is_not_flattened():
    strat = _plain_strategy()
    held = Position(contract_id=CPI_T01, side=Side.BUY, quantity=5, avg_entry_cents=80)
    assert _strategy_signals(strat, _quoted_client(), CPI_T01, [held]) == []


def test_the_take_price_comes_from_the_order_book_before_the_market_data():
    from sibyl.markets.base import MarketData

    strat = _plain_strategy()
    client = _quoted_client(84, 88)  # the book: bid 84
    md = MarketData(
        contract_id=CPI_T01,
        last_price_cents=70,
        yes_bid_cents=60,
        yes_ask_cents=90,
        volume_24h=0,
        open_interest=0,
    )
    (sig,) = _strategy_signals(strat, client, CPI_T01, [_yes(CPI_T01, 50, 80)], md=md)
    assert sig.price_cents == 16
    (sig,) = _strategy_signals(strat, client, CPI_T01, [_no(CPI_T01, 50, 20)], md=md)
    assert sig.price_cents == 88  # the book's ask, not the market data's 90
    (sig,) = _strategy_signals(
        strat, client, CPI_T01, [_yes(CPI_T01, 50, 80)], md=md, with_book=False
    )
    assert sig.price_cents == 40  # no book: 100 - market-data bid 60
    (sig,) = _strategy_signals(
        strat, client, CPI_T01, [_no(CPI_T01, 50, 20)], md=md, with_book=False
    )
    assert sig.price_cents == 90  # no book: the market-data ask


def test_with_no_bid_anywhere_the_exit_falls_back_to_the_market_price():
    from sibyl.markets.base import MarketData

    strat = _plain_strategy()
    md = MarketData(
        contract_id=CPI_T01,
        last_price_cents=70,
        yes_bid_cents=None,
        yes_ask_cents=None,
        volume_24h=0,
        open_interest=0,
    )
    (sig,) = _strategy_signals(
        strat, _quoted_client(), CPI_T01, [_yes(CPI_T01, 50, 80)], md=md, with_book=False
    )
    assert (sig.side, sig.price_cents) == (Side.NO, 30)
    md0 = MarketData(
        contract_id=CPI_T01,
        last_price_cents=0,
        yes_bid_cents=0,
        yes_ask_cents=0,
        volume_24h=0,
        open_interest=0,
    )
    assert (
        _strategy_signals(
            strat, _quoted_client(), CPI_T01, [_yes(CPI_T01, 50, 80)], md=md0, with_book=False
        )
        == []
    )


# -- fold r1: every exit price is 1..99, and the 1..99 bounds are pinned from both sides


def _book(bid: int | None, ask: int | None, *, bid_qty: int = 10, ask_qty: int = 10):
    from sibyl.markets.base import OrderBook, OrderBookLevel

    return OrderBook(
        CPI_T01,
        [OrderBookLevel(bid, bid_qty)] if bid is not None else [],
        [OrderBookLevel(ask, ask_qty)] if ask is not None else [],
    )


def _md(bid: int, ask: int, last: int = 0):
    from sibyl.markets.base import MarketData

    return MarketData(
        contract_id=CPI_T01,
        last_price_cents=last,
        yes_bid_cents=bid,
        yes_ask_cents=ask,
        volume_24h=0,
        open_interest=0,
    )


def _book_signals(
    strat: DirectionalStrategy, held: Position, book: Any, md: Any
) -> list[tuple[Side, int, int]]:
    async def go() -> list[Signal]:
        return await strat.on_market_data(CPI_T01, md, book, positions=[held])

    return [(s.side, s.quantity, s.price_cents) for s in asyncio.run(go())]


@pytest.mark.parametrize(
    "held, bid, ask, bid_qty, ask_qty",
    [
        # bid 0 / ask 1: no 1..99 bid anywhere, the microprice rounds to 0, and the
        # fallback bought NO at 100 - 0 = 100.
        (_yes(CPI_T01, 50, 80), 0, 1, 10, 10),
        # bid 99 / ask 100, bid-heavy: no 1..99 ask anywhere, the microprice rounds to
        # 100, and the fallback bought YES at 100.
        (_no(CPI_T01, 50, 20), 99, 100, 1000, 1),
    ],
    ids=["yes-held-bid0-ask1", "no-held-bid99-ask100"],
)
def test_the_market_price_fallback_never_emits_an_exit_outside_1_to_99(
    held, bid, ask, bid_qty, ask_qty
):
    """Fold A: a 100-cent take is not a price; emit nothing and retry next cycle."""
    strat = _plain_strategy()
    book = _book(bid, ask, bid_qty=bid_qty, ask_qty=ask_qty)
    assert _book_signals(strat, held, book, _md(0, 0)) == []


def test_control_the_fallback_still_exits_at_99_when_the_book_allows_it():
    strat = _plain_strategy()
    out = _book_signals(strat, _yes(CPI_T01, 50, 80), _book(1, 99), _md(0, 0))
    assert out == [(Side.NO, 50, 99)]


# The market data carries a valid 60/90 quote, so a book level outside 1..99 falls
# through to it, and the expected price says which source won.
@pytest.mark.parametrize(
    "book_bid, expected",
    [(0, 40), (1, 99), (50, 50), (99, 1), (100, 40)],
    ids=["bid0-falls-through", "bid1-taken", "bid50-control", "bid99-taken", "bid100-falls"],
)
def test_the_yes_held_exit_takes_a_book_bid_only_inside_1_to_99(book_bid, expected):
    """Fold B: buying NO pays 100 - bid; 1 and 99 are book prices, 0 and 100 are not."""
    strat = _plain_strategy()
    out = _book_signals(strat, _yes(CPI_T01, 50, 80), _book(book_bid, 99), _md(60, 90))
    assert out == [(Side.NO, 50, expected)]


@pytest.mark.parametrize(
    "book_ask, expected",
    [(0, 90), (1, 1), (50, 50), (99, 99), (100, 90)],
    ids=["ask0-falls-through", "ask1-taken", "ask50-control", "ask99-taken", "ask100-falls"],
)
def test_the_no_held_exit_takes_a_book_ask_only_inside_1_to_99(book_ask, expected):
    """Fold B: buying YES pays the ask; 1 and 99 are book prices, 0 and 100 are not."""
    strat = _plain_strategy()
    out = _book_signals(strat, _no(CPI_T01, 50, 20), _book(1, book_ask), _md(60, 90))
    assert out == [(Side.YES, 50, expected)]


def test_the_flatten_clears_a_pending_partial_exit_mark():
    strat = _plain_strategy()
    strat._partial_exits.add(CPI_T01)
    assert _strategy_signals(strat, _quoted_client(), CPI_T01, [_yes(CPI_T01, 50, 80)])
    assert CPI_T01 not in strat._partial_exits


# -- the risk ladder: no exemption, the remainder exits later -------------------------


def test_a_liquidity_scaled_exit_leaves_a_remainder_that_exits_next_cycle(tmp_path):
    """Spread 10/85 = 11.8%: between the 8% scale and the 15% block, the gate scales the
    exit down. Not exempted; the remainder exits on the next cycles until flat."""
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)], quotes={CPI_T01: (80, 90)})
    book.tick(CPI_T01)
    first = book.fills(CPI_T01)
    assert len(first) == 1 and 0 < first[0][1] < 50
    assert book.layers[0][1] == "all_passed"

    for _ in range(20):
        if book.held(CPI_T01) is None:
            break
        book.tick(CPI_T01)
    assert book.held(CPI_T01) is None
    assert sum(q for _s, q, _p in book.fills(CPI_T01)) == 50
    assert all(s == "no" and p == 20 for s, _q, p in book.fills(CPI_T01))
    assert book.recorded == [] and book.db.inserts == []


def test_a_liquidity_blocked_exit_retries_and_closes_when_the_spread_tightens(tmp_path):
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)], quotes={CPI_T01: (70, 90)})
    book.tick(CPI_T01)
    book.tick(CPI_T01)
    assert book.placed == []
    assert [layer for _c, layer, _q, _a in book.layers] == ["liquidity", "liquidity"]
    book.client.update_quote(CPI_T01, 84, 88)
    book.tick(CPI_T01)
    assert book.placed == [(CPI_T01, "no", 50, 16)]
    assert book.held(CPI_T01) is None


class _ScaleCVaR:
    def check(self, signal):
        return CVaRCheckResult(approved=True, scale=0.5, is_elevated=True, cvar_cents=1)


class _ScaleDrift:
    def check(self, signal):
        return DriftGateResult(approved=True, scale=0.5, is_drifting=True, reason="t")


@pytest.mark.parametrize(
    "gates", [{"cvar_gate": _ScaleCVaR()}, {"drift_gate": _ScaleDrift()}], ids=["cvar", "drift"]
)
def test_a_cvar_or_drift_scaled_exit_closes_over_cycles(tmp_path, gates):
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)], **gates)
    book.tick(CPI_T01)
    assert book.fills(CPI_T01) == [("no", 25, 16)]
    for _ in range(10):
        if book.held(CPI_T01) is None:
            break
        book.tick(CPI_T01)
    assert book.held(CPI_T01) is None
    assert sum(q for _s, q, _p in book.fills(CPI_T01)) == 50


def test_a_resting_exit_is_not_duplicated(tmp_path):
    """With conservative fills the take-price exit rests. Later cycles re-emit it, and the
    executor's one-live-exit guard keeps a single order on the book."""
    book = _Book(tmp_path, [_yes(CPI_T01, 50, 80)], conservative_fill=True)
    for _ in range(4):
        book.tick(CPI_T01)
    assert book.placed == [(CPI_T01, "no", 50, 16)]
    assert len(book.client._resting_orders[CPI_T01]) == 1
    assert book.held(CPI_T01) == ("yes", 50)
