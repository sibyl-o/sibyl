"""A tripped kill switch stops ORDERS, never OBSERVATION (#2373).

Before #2373 the per-contract loop's first statement was ``if kill_switch.is_triggered:
break``. A tripped paper book therefore read no market data, priced nothing and recorded
no predictions. For paper-weather that stalls the ``weather_baseline`` cohort the RSI
tournament scores, from the first tripped cycle, and a book that restarts halted (#2374)
stalls for good. Layer 1 of ``RiskManager.check_signal`` already refuses every order, entry
or exit (``risk_manager.py`` ``_check_kill_switch``), so the break guarded nothing that
Layer 1 did not.

Two harnesses:

* **The live weather composition** of ``test_weather_baseline_aliveness.py``: the real
  factory, ``PaperMarketClient``, the Kalshi quote feed stubbed at ``httpx``, the
  ``weather_v2`` model and the ledger's capturing db. It drives the observation property
  through the real recorder. Feature health is OFF here, as pytest allows: with it on,
  every signal refuses at Layer 4 ("no features available") and the untripped control
  places nothing, which would make "a tripped book places no order" vacuous.
* **A real ``RiskManager`` and ``KillSwitch`` behind a stub strategy,** for the exit
  control and the per-trip breach reporting, where Layer 1 itself must run.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.markets.base import MarketClient, OrderBook, Position, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

from ..pg_seal import seal_database
from .test_live_trader_crypto_full_ladder import _md
from .test_weather_baseline_aliveness import (
    BOOK,
    CONTRACTS,
    MODEL_ID,
    _CapturingDb,
    _config,
    _install_forecast_seam,
    _install_kalshi_transport,
    _install_registry,
    _observations,
    _rows,
    _throwaway_kalshi_pem,
)


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """HERMETIC BY CONSTRUCTION (#2373 rounds 2-3). Composing a book builds a ``PgEventBus``
    (it connects for LISTEN/NOTIFY), and a trip consults ``LessonsStore`` through
    ``sibyl.db``. Unsealed, both opened a real libpq connection to whatever host the
    environment names. Sealed here (``tests/unit/pg_seal.py``), and measured: no test may
    reach libpq."""
    seal = seal_database(monkeypatch)
    yield seal
    assert seal.reached_libpq == 0, "a connection attempt got past the seal to libpq"


def test_every_test_in_this_module_is_sealed(request):
    """The seal must be AUTOUSE: a test that forgot to ask for it would reach a database."""
    assert "no_database" in request.fixturenames


# --------------------------------------------------------------------------------------
# The live weather composition
# --------------------------------------------------------------------------------------


class _Seams:
    """What the book sent out: orders placed on the paper client, any non-GET request
    to the venue, and every risk verdict."""

    def __init__(self) -> None:
        self.placed: list[tuple[str, Any]] = []
        self.venue_writes: list[str] = []
        self.checks: list[tuple[str, str, str]] = []  # (contract, side, layer)


def _compose_book(
    tmp_path: Path,
    monkeypatch,
    *,
    checkpoint: Path | None = None,
    enforce_kill_switch: bool = True,
):
    import httpx

    monkeypatch.setenv("KALSHI_KEY_ID", "aliveness-test-key")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY", _throwaway_kalshi_pem())
    _install_kalshi_transport(monkeypatch)
    _install_forecast_seam(monkeypatch)
    _install_registry(tmp_path, monkeypatch)
    seams = _Seams()

    served = httpx.AsyncClient.request

    async def request(self, method: str, url: Any, *args: Any, **kwargs: Any):
        if method.upper() != "GET":
            seams.venue_writes.append(f"{method} {url}")
        return await served(self, method, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", request)

    from sibyl.cli.factory import create_live_trader

    cfg = _config(tmp_path, tournament_model_id=MODEL_ID)
    cfg.risk.enforce_feature_health = False
    cfg.risk.enforce_kill_switch = enforce_kill_switch
    if checkpoint is not None:
        cfg.trader.checkpoint_path = str(checkpoint)
    trader = create_live_trader(cfg, strategy="directional", domain="weather", paper=True)
    db = _CapturingDb()
    trader._alpha_ledger = AlphaEventLedger(db=db)

    client = trader._client
    for name in ("place_order", "batch_place_orders"):
        placed_by = getattr(client, name, None)
        if placed_by is None:
            continue

        async def spy(*args: Any, _orig=placed_by, _name=name, **kwargs: Any):
            seams.placed.append((_name, args))
            return await _orig(*args, **kwargs)

        monkeypatch.setattr(client, name, spy)

    checked_by = trader._risk_manager.check_signal

    def check(signal, *args: Any, **kwargs: Any):
        result = checked_by(signal, *args, **kwargs)
        seams.checks.append((signal.contract_id, signal.side.value, result.layer))
        return result

    monkeypatch.setattr(trader._risk_manager, "check_signal", check)
    return trader, db, seams


def _cycle(trader, *, trip: str | None = None) -> None:
    async def go() -> None:
        await trader.start()
        if trip is not None:
            trader._risk_manager.kill_switch.manual_trigger(trip)
        try:
            await trader._poll_cycle()
        finally:
            await trader.stop()

    asyncio.run(go())


def _decisions(db: _CapturingDb) -> list[dict[str, Any]]:
    return [r for r in _rows(db) if r["strategy"] != "weather_baseline"]


def test_untripped_the_book_places_orders_and_records(tmp_path, monkeypatch):
    """The CONTROL that makes the tripped tests' "no order" mean something: the same
    book, untripped, does place orders."""
    trader, db, seams = _compose_book(tmp_path, monkeypatch)
    _cycle(trader)
    assert seams.placed, f"vacuous: the untripped book placed nothing; checks {seams.checks}"
    assert _decisions(db), "vacuous: the untripped book wrote no decision row"
    assert {r["contract_id"] for r in _observations(db)} == set(CONTRACTS)


def _assert_observed_and_placed_nothing(db: _CapturingDb, seams: _Seams) -> None:
    assert {r["contract_id"] for r in _observations(db)} == set(CONTRACTS), (
        "a tripped book must still record its weather_baseline cohort, one cell per "
        f"scanned strike; got {sorted(r['contract_id'] for r in _observations(db))}"
    )
    assert seams.checks, "the book priced nothing: no signal reached the risk ladder"
    assert {layer for _, _, layer in seams.checks} == {"kill_switch"}, seams.checks
    assert {r["contract_id"] for r in _decisions(db)} == {c for c, _, _ in seams.checks}, (
        "every signal the tripped book priced must leave its decision row"
    )
    assert seams.placed == [], f"a tripped book placed orders: {seams.placed}"
    assert seams.venue_writes == [], f"a tripped book wrote to the venue: {seams.venue_writes}"


def test_a_tripped_book_records_its_cohort_and_decisions_and_places_no_order(tmp_path, monkeypatch):
    """The S2' property: a trip stops orders, never observation."""
    trader, db, seams = _compose_book(tmp_path, monkeypatch)
    _cycle(trader, trip="test #2373")
    assert trader._risk_manager.kill_switch.is_triggered
    _assert_observed_and_placed_nothing(db, seams)


def test_a_book_restored_tripped_still_observes_and_places_no_order(tmp_path, monkeypatch):
    """The live case: a book whose checkpoint holds a trip (the hourly reset refuses an
    equity <= 0, so it restarts halted, #2374) must still observe."""
    ks = KillSwitch(initial_equity_cents=100_000)
    ks.manual_trigger("restored #2373")
    checkpoint = tmp_path / "paper_state_weather_v2.json"
    PnLTracker(initial_equity_cents=100_000).save_checkpoint(
        checkpoint, kill_switch_state=ks.snapshot_state()
    )
    trader, db, seams = _compose_book(tmp_path, monkeypatch, checkpoint=checkpoint)
    assert trader._risk_manager.kill_switch.is_triggered, "the checkpoint's trip was not restored"
    _cycle(trader)
    assert trader._risk_manager.kill_switch.is_triggered
    _assert_observed_and_placed_nothing(db, seams)


def test_with_layer_1_overridden_a_tripped_book_still_places_no_order(tmp_path, monkeypatch):
    """#2373 round 2, CODE 1 (the verifier's override scenario). With the operator override
    (enforce_kill_switch=False) Layer 1 does not run, so the ladder APPROVES. The trip break
    this loop used to have was the only barrier on the tick chain (base: 0 orders; round 1:
    4). The direct trip gate after check_signal restores it, and the book still observes."""
    trader, db, seams = _compose_book(tmp_path, monkeypatch, enforce_kill_switch=False)
    _cycle(trader, trip="test #2373 override")
    assert trader._risk_manager.kill_switch.is_triggered
    assert {r["contract_id"] for r in _observations(db)} == set(CONTRACTS)
    assert seams.checks and {layer for _, _, layer in seams.checks} == {"all_passed"}, (
        "vacuous: the override did not take Layer 1 out"
    )
    assert {r["contract_id"] for r in _decisions(db)} == {c for c, _, _ in seams.checks}
    assert seams.placed == [], f"a tripped book placed orders under the override: {seams.placed}"
    assert seams.venue_writes == []


def test_control_with_layer_1_overridden_an_untripped_book_places_orders(tmp_path, monkeypatch):
    """#2373 round 3 (N2c survived round 2): the direct gate keys on the TRIP, never on the
    override flag. Overridden and untripped, the book trades as on base."""
    trader, _db, seams = _compose_book(tmp_path, monkeypatch, enforce_kill_switch=False)
    _cycle(trader)
    assert not trader._risk_manager.kill_switch.is_triggered
    assert seams.placed, "an overridden, untripped book must still place its orders"


def _price_feed_of(trader, kind):
    feeds = [trader._price_feed]
    while feeds:
        f = feeds.pop()
        if isinstance(f, kind):
            return f
        feeds.extend(getattr(f, "_feeds", ()))
    raise AssertionError(f"no {kind.__name__} composed")


def _stale_book_fills(tmp_path, monkeypatch, *, trip: bool) -> list[tuple[str, str, int, int]]:
    """The round-1 verifier's scenario. A YES order rests at the SYNTHETIC ask (below the
    venue's). Then the venue goes one-sided on the contract, its quote ages out, and the
    authenticated price feed skips it (three failures), so only the loop's own paper
    price sync can move the book. Returns the fills of the cycle after that."""
    from datetime import timedelta

    from sibyl.execution.price_feed import KalshiPriceFeed
    from sibyl.execution.quote_feed import KalshiQuoteFeed

    trader, _db, _seams = _compose_book(tmp_path, monkeypatch)
    client = trader._client
    quotes = _price_feed_of(trader, KalshiQuoteFeed)
    prices = _price_feed_of(trader, KalshiPriceFeed)
    cid = CONTRACTS[3]
    bid, ask = BOOK[cid]
    fills: list[tuple[str, str, int, int]] = []

    async def go() -> None:
        await trader.start()
        try:
            quotes._last_sweep_at = None
            await trader._poll_cycle()  # installs the fresh kalshi_live quotes
            market = client._markets[cid]
            synthetic_ask = market.mid_price_cents + market.half_spread_cents
            assert synthetic_ask < ask, "not the scenario: the synthetic ask must undercut"
            rest = Signal(
                contract_id=cid,
                side=Side.YES,
                quantity=2,
                price_cents=synthetic_ask,
                edge_cents=5,
                model_prob=0.5,
                confidence=0.5,
                strategy="rest",
                domain="weather",
            ).to_order()
            assert (await client.place_order(rest)).is_active, "the order must REST"
            if trip:
                trader._risk_manager.kill_switch.manual_trigger("test #2373 stale book")
            monkeypatch.setitem(BOOK, cid, (bid, 0))  # the venue goes one-sided
            market.quote_updated_at = datetime.now(UTC) - timedelta(seconds=1000)
            prices._failures[cid] = 3
            before = len(client._fills)
            quotes._last_sweep_at = None
            await trader._poll_cycle()
            fills.extend(
                (f.contract_id, f.side.value, f.price_cents, f.quantity)
                for f in client._fills[before:]
            )
        finally:
            await trader.stop()

    asyncio.run(go())
    return fills


def test_a_tripped_book_does_not_sweep_fill_a_resting_order_against_a_stale_book(
    tmp_path, monkeypatch
):
    """#2373 round 2, CODE 2. The loop's paper price sync (set_price) re-sweeps resting
    orders; against a stale synthetic book it FILLED the resting YES while tripped (round 1:
    YES 2@49; base, whose trip break skipped the sync: none). Skipped while tripped."""
    assert _stale_book_fills(tmp_path, monkeypatch, trip=True) == []


def test_control_untripped_the_same_book_does_fill_the_resting_order(tmp_path, monkeypatch):
    """The control that makes the red above mean something: untripped, the same sync fills
    the resting order, exactly (the fill the round-1 head made while tripped)."""
    assert _stale_book_fills(tmp_path, monkeypatch, trip=False) == [(CONTRACTS[3], "yes", 49, 2)]


# --------------------------------------------------------------------------------------
# A real risk ladder behind a stub strategy
# --------------------------------------------------------------------------------------

CID_A = "KXHIGHNY-26OCT01-B80.5"
CID_B = "KXHIGHNY-26OCT01-B82.5"


def _signal(cid: str, side: Side = Side.YES, **metadata: Any) -> Signal:
    # domain "nfl": not a pre-gate record domain, so no ledger row is attempted
    return Signal(
        contract_id=cid,
        side=side,
        quantity=5,
        price_cents=45,
        edge_cents=6,
        model_prob=0.51,
        confidence=0.8,
        strategy="stub",
        domain="nfl",
        metadata=dict(metadata),
    )


def _ladder_trader(
    contracts: list[str],
    *,
    tick: Any = None,
    cycle: Any = None,
    held: list[Position] | None = None,
    enforce_feature_health: bool = False,
    enforce_data_quality_halt: bool = False,
    enforce_kill_switch: bool = True,
):
    """A LiveTrader with a REAL RiskManager (so Layer 1 runs) and a stub strategy.
    ``tick(cid)`` and ``cycle()`` return the signals the strategy emits."""
    config = LiveTraderConfig(mode="paper", contract_ids=contracts, poll_interval_seconds=0.01)

    client = AsyncMock(spec=MarketClient)
    client.get_market_data = AsyncMock(side_effect=lambda cid: _md(cid))
    client.get_orderbook = AsyncMock(side_effect=lambda cid: OrderBook(contract_id=cid))
    client.get_positions = AsyncMock(return_value=list(held or []))
    client.get_balance_cents = AsyncMock(return_value=100_000)

    strategy = AsyncMock(spec=TradingStrategy)
    strategy.on_market_data = AsyncMock(
        side_effect=lambda cid, *a, **k: list(tick(cid)) if tick else []
    )
    strategy.generate_cycle_signals = AsyncMock(
        side_effect=lambda *a, **k: list(cycle()) if cycle else []
    )

    risk = RiskManager(
        bankroll_cents=100_000,
        # groups configured and no features supplied: Layer 4 refuses (fail-safe)
        feature_groups=NFL_FEATURE_GROUPS if enforce_feature_health else None,
        config=RiskManagerConfig(
            enforce_feature_health=enforce_feature_health,
            enforce_data_quality_halt=enforce_data_quality_halt,
            enforce_kill_switch=enforce_kill_switch,
        ),
    )

    executor = AsyncMock(spec=TradeExecutor)
    executor.submit_signal = AsyncMock(return_value=None)
    executor.cancel_all = AsyncMock(return_value=0)
    executor.on_fill = None
    executor.queue_full = False
    executor.pending_count = 0
    executor.snapshot_tracked_orders = MagicMock(return_value=[])
    executor.sweep_stale_orders = AsyncMock(return_value=[])
    executor.evict_stale_tracked = MagicMock(return_value=0)

    pnl_tracker = MagicMock(spec=PnLTracker)
    pnl_tracker.total_equity_cents = 100_000
    pnl_tracker.open_position_ids = set()

    trade_logger = MagicMock()
    alert_manager = MagicMock()
    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk,
        executor=executor,
        pnl_tracker=pnl_tracker,
        trade_logger=trade_logger,
        alert_manager=alert_manager,
    )
    trader._alpha_ledger = AlphaEventLedger(db=_CapturingDb())
    trader._audit = MagicMock()
    # what start() sets; without it the per-contract loop ends at its first check and
    # the tick chain is never exercised
    trader._running = True
    return trader, {
        "executor": executor,
        "trade_logger": trade_logger,
        "alert_manager": alert_manager,
        "audit": trader._audit,
        "strategy": strategy,
    }


def _run(trader, cycles: int = 1) -> list[int]:
    """Run the cycles; return each cycle's ``_cycle_signals`` length."""
    sizes: list[int] = []

    async def go() -> None:
        for _ in range(cycles):
            await trader._poll_cycle()
            sizes.append(len(trader._cycle_signals))

    asyncio.run(go())
    return sizes


def _layers(audit: MagicMock) -> list[str]:
    return [c.args[1].layer for c in audit.log_risk_check.call_args_list]


def test_an_exit_under_a_trip_is_refused_on_both_chains_and_places_no_order():
    """The exit CONTROL (#2373 ruling (c): no exit carve-out). A held YES position and its
    exit (an opposite-side signal tagged ``exit``) are refused at Layer 1 on the cycle
    chain and on the tick chain, and nothing is submitted. It passes on the old code too
    (the cycle chain ran before the old break), pinning today's behaviour."""
    held = [Position(contract_id=CID_A, side=Side.YES, quantity=5, avg_entry_cents=40)]

    def exit_of(cid: str) -> list[Signal]:
        return [_signal(cid, Side.NO, exit=True)] if cid == CID_A else []

    trader, m = _ladder_trader([CID_A], tick=exit_of, cycle=lambda: exit_of(CID_A), held=held)
    trader._risk_manager.kill_switch.manual_trigger("test #2373 exit control")
    _run(trader)

    layers = _layers(m["audit"])
    assert layers, "vacuous: no exit reached the risk ladder"
    assert set(layers) == {"kill_switch"}, layers
    m["executor"].submit_signal.assert_not_awaited()


def test_a_trip_skips_the_stale_maker_requote_and_still_evicts():
    """#2373 round 2 (M8 survived round 1). The requote cancels a stale maker order and
    RE-SUBMITS it without check_signal, an order path Layer 1 never sees, so its trip gate
    is the only one. Under a trip it must not run; untripped it does. Eviction of old
    tracked orders is bookkeeping and runs either way."""
    trader, m = _ladder_trader([CID_A])
    _run(trader)
    assert m["executor"].sweep_stale_orders.await_count == 1, "the control: untripped, it runs"
    trader._risk_manager.kill_switch.manual_trigger("test #2373 requote")
    _run(trader, cycles=2)
    assert m["executor"].sweep_stale_orders.await_count == 1, "a tripped book requoted"
    assert m["executor"].evict_stale_tracked.call_count == 3


def _two_per_contract(cid: str) -> list[Signal]:
    return [_signal(cid), _signal(cid, Side.NO)]


def test_one_trip_reports_its_first_refusal_in_full_and_counts_the_rest(caplog):
    """#2373 ruling (a): under one trip, K cycles x N refusals write ONE full breach line and
    ONE alert, and count the rest. The pre-gate row, the audit row and ``_cycle_signals``
    stay per signal."""
    trader, m = _ladder_trader(
        [CID_A, CID_B], tick=_two_per_contract, cycle=lambda: [_signal(CID_A)]
    )
    trader._risk_manager.kill_switch.manual_trigger("test #2373 one trip")
    with caplog.at_level(logging.INFO, logger="sibyl.execution.live_trader"):
        sizes = _run(trader, cycles=3)

    per_cycle = 1 + 2 * 2  # one cycle signal, two tick signals on each of two contracts
    assert sizes == [per_cycle] * 3, "every refused signal stays in _cycle_signals"
    assert _layers(m["audit"]) == ["kill_switch"] * (3 * per_cycle), "an audit row per signal"
    assert m["trade_logger"].log_signal.call_count == 3 * per_cycle
    assert m["trade_logger"].log_risk_breach.call_count == 1
    assert m["alert_manager"].alert_risk_breach.call_count == 1
    counted = [int(x) for x in re.findall(r"kill_switch_breaches_counted=(\d+)", caplog.text)]
    assert counted == [per_cycle - 1, per_cycle, per_cycle], caplog.text
    assert trader.stats["kill_switch_breaches_counted"] == 3 * per_cycle - 1
    m["executor"].submit_signal.assert_not_awaited()


def test_a_new_trip_reports_its_first_refusal_again():
    """CONTROL against over-suppression: the counting is per TRIP (keyed on the trip
    event), not per process. A new trip reports its first refusal again. (It is not a
    control on the old code, which reported every refusal: 4 here.)"""
    trader, m = _ladder_trader([CID_A], cycle=lambda: [_signal(CID_A)])
    ks = trader._risk_manager.kill_switch
    ks.manual_trigger("first trip")
    _run(trader, cycles=2)
    first = ks.trigger_event
    ks.reset()
    ks.manual_trigger("second trip")
    assert ks.trigger_event is not first
    _run(trader, cycles=2)
    assert m["trade_logger"].log_risk_breach.call_count == 2
    assert m["alert_manager"].alert_risk_breach.call_count == 2


def test_a_trip_restored_from_a_checkpoint_reports_its_first_refusal():
    """A restored trip carries no event (``trigger_event`` is None), so its key is None.
    Its first refusal must still be reported once, and the rest counted."""
    tripped = KillSwitch(initial_equity_cents=100_000)
    tripped.manual_trigger("before the restart")
    trader, m = _ladder_trader([CID_A], cycle=lambda: [_signal(CID_A)])
    ks = trader._risk_manager.kill_switch
    ks.restore_state(tripped.snapshot_state())
    assert ks.is_triggered and ks.trigger_event is None, "not the restored-trip shape"
    _run(trader, cycles=3)
    assert m["trade_logger"].log_risk_breach.call_count == 1
    assert m["alert_manager"].alert_risk_breach.call_count == 1
    assert trader.stats["kill_switch_breaches_counted"] == 2


def test_every_other_layer_is_still_reported_every_time():
    """CONTROL: only kill-switch refusals are counted. Feature health (no features
    available) refuses every signal, and every one is reported, as before."""
    trader, m = _ladder_trader([CID_A], cycle=lambda: [_signal(CID_A)], enforce_feature_health=True)
    _run(trader, cycles=3)
    assert set(_layers(m["audit"])) == {"feature_health"}
    assert m["trade_logger"].log_risk_breach.call_count == 3
    assert m["alert_manager"].alert_risk_breach.call_count == 3


def test_a_data_quality_halt_is_still_reported_every_time(monkeypatch):
    """CONTROL: the data-quality halt also refuses with layer "kill_switch", but it is not a
    trip (the switch is untripped and has no event), so every refusal is reported."""
    monkeypatch.setattr("sibyl.risk.data_quality_halt.is_halted", lambda *a, **k: True)
    trader, m = _ladder_trader(
        [CID_A], cycle=lambda: [_signal(CID_A)], enforce_data_quality_halt=True
    )
    _run(trader, cycles=3)
    assert not trader._risk_manager.kill_switch.is_triggered
    assert set(_layers(m["audit"])) == {"kill_switch"}
    assert m["trade_logger"].log_risk_breach.call_count == 3
    assert m["alert_manager"].alert_risk_breach.call_count == 3


def _reasons(audit: MagicMock) -> list[str]:
    return [c.args[1].reason for c in audit.log_risk_check.call_args_list]


def test_the_direct_gate_refuses_as_the_kill_switch_and_is_never_cached(caplog):
    """#2373 round 3 (N6 survived round 2). Under the override (Layer 1 not enforced) the
    direct gate's refusal is a KILL-SWITCH refusal:
    * its layer is ``kill_switch``, so the first is reported and the rest are counted;
    * it stays out of the 5-minute rejection cache, so it cannot outlive a reset: the cycle
      after the reset trades.
    Relabelled to any other layer, it would be cached and the post-reset signal skipped."""
    trader, m = _ladder_trader([CID_A], tick=lambda cid: [_signal(cid)], enforce_kill_switch=False)
    ks = trader._risk_manager.kill_switch
    ks.manual_trigger("test #2373 override")
    with caplog.at_level(logging.INFO, logger="sibyl.execution.live_trader"):
        _run(trader, cycles=3)
    assert set(_layers(m["audit"])) == {"kill_switch"}
    assert set(_reasons(m["audit"])) == {"Kill switch active (direct trip gate)"}
    assert trader._signal_rejection_cache == {}, "a trip's refusal must never be cached"
    assert m["trade_logger"].log_risk_breach.call_count == 1
    assert m["alert_manager"].alert_risk_breach.call_count == 1
    assert trader.stats["kill_switch_breaches_counted"] == 2
    m["executor"].submit_signal.assert_not_awaited()
    ks.reset()
    _run(trader)
    m["executor"].submit_signal.assert_awaited_once()


def test_control_with_layer_1_overridden_an_untripped_ladder_submits():
    """The ladder form of the untripped override control (N2c)."""
    trader, m = _ladder_trader([CID_A], tick=lambda cid: [_signal(cid)], enforce_kill_switch=False)
    _run(trader)
    m["executor"].submit_signal.assert_awaited_once()


def test_while_tripped_no_data_quality_refusal_can_arise(monkeypatch):
    """The invariant _report_risk_breach's docstring rests on (#2373 round 3, item 5).
    Enforced, Layer 1 returns the TRIP's refusal before it reads the data-quality halt.
    Overridden, Layer 1 does not run at all, and the direct gate is the refusal."""
    monkeypatch.setattr("sibyl.risk.data_quality_halt.is_halted", lambda *a, **k: True)
    enforced, m1 = _ladder_trader(
        [CID_A], cycle=lambda: [_signal(CID_A)], enforce_data_quality_halt=True
    )
    enforced._risk_manager.kill_switch.manual_trigger("the trip")
    _run(enforced)
    assert _reasons(m1["audit"]) == ["Kill switch active: manual: the trip"]

    overridden, m2 = _ladder_trader(
        [CID_A],
        tick=lambda cid: [_signal(cid)],
        enforce_data_quality_halt=True,
        enforce_kill_switch=False,
    )
    overridden._risk_manager.kill_switch.manual_trigger("the trip")
    _run(overridden)
    assert _reasons(m2["audit"]) == ["Kill switch active (direct trip gate)"]
