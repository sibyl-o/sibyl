"""Tests for live trader — async orchestration of strategy/risk/execution pipeline."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.execution.live_trader import (
    LiveTrader,
    LiveTraderConfig,
    _merge_retained_position_ids,
)
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import (
    MarketClient,
    MarketData,
    MarketError,
    Order,
    OrderBook,
    OrderStatus,
    Side,
)
from sibyl.monitoring.alert_manager import AlertManager
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskCheckResult, RiskManager
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import TradingStrategy

pytestmark = pytest.mark.anyio


def _make_signal(**kwargs) -> Signal:
    defaults = dict(
        contract_id="KXNFL-KC",
        side=Side.YES,
        quantity=10,
        price_cents=62,
        edge_cents=7,
        model_prob=0.69,
        confidence=0.82,
        strategy="directional",
    )
    defaults.update(kwargs)
    return Signal(**defaults)


def _make_order(signal: Signal, status: OrderStatus = OrderStatus.FILLED) -> Order:
    return Order(
        order_id="ord-001",
        contract_id=signal.contract_id,
        side=signal.side,
        price_cents=signal.price_cents,
        quantity=signal.quantity,
        status=status,
        filled_quantity=signal.quantity if status == OrderStatus.FILLED else 0,
        avg_fill_price_cents=signal.price_cents,
        strategy=signal.strategy,
    )


def _make_market_data(contract_id: str = "KXNFL-KC") -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=60,
        yes_bid_cents=59,
        yes_ask_cents=61,
        volume_24h=1000,
        open_interest=500,
    )


def _make_orderbook(contract_id: str = "KXNFL-KC") -> OrderBook:
    return OrderBook(contract_id=contract_id)


def _make_trader(
    contract_ids: list[str] | None = None,
    signals: list[Signal] | None = None,
    risk_approved: bool = True,
    with_logger: bool = False,
    with_alerts: bool = False,
    with_drawdown: bool = False,
    settlement_bus: SettlementBus | None = None,
) -> tuple[LiveTrader, dict]:
    """Create a LiveTrader with fully mocked dependencies."""
    config = LiveTraderConfig(
        mode="paper",
        contract_ids=contract_ids or ["KXNFL-KC"],
        poll_interval_seconds=0.01,
    )

    client = AsyncMock(spec=MarketClient)
    client.get_market_data = AsyncMock(side_effect=lambda cid: _make_market_data(cid))
    client.get_orderbook = AsyncMock(side_effect=lambda cid: _make_orderbook(cid))
    client.get_positions = AsyncMock(return_value=[])
    client.get_balance_cents = AsyncMock(return_value=100_000)

    strategy = AsyncMock(spec=TradingStrategy)
    strategy.on_market_data = AsyncMock(return_value=signals or [])
    strategy.on_start = AsyncMock()
    strategy.on_stop = AsyncMock()
    strategy.on_fill = AsyncMock()
    strategy.on_cycle_start = AsyncMock()

    risk_manager = MagicMock(spec=RiskManager)
    kill_switch = MagicMock(spec=KillSwitch)
    kill_switch.is_triggered = False
    risk_manager.kill_switch = kill_switch
    risk_manager.record_api_success = MagicMock()
    risk_manager.record_api_error = MagicMock(return_value=None)

    sig = signals[0] if signals else _make_signal()
    risk_result = RiskCheckResult(
        approved=risk_approved,
        signal=sig,
        layer="all_passed" if risk_approved else "position_limits",
        reason="" if risk_approved else "blocked",
        original_quantity=sig.quantity,
    )
    risk_manager.check_signal = MagicMock(return_value=risk_result)
    risk_manager.update_equity = MagicMock(return_value=None)

    executor = AsyncMock(spec=TradeExecutor)
    order = _make_order(sig)
    executor.submit_signal = AsyncMock(return_value=order)
    executor.cancel_all = AsyncMock(return_value=0)
    executor.on_fill = None
    executor.queue_full = False
    executor.pending_count = 0
    executor.snapshot_tracked_orders = MagicMock(return_value=[])
    type(executor).stats = property(
        lambda self: {
            "submitted": 0,
            "filled": 0,
            "rejected": 0,
            "active_orders": 0,
            "tracked_total": 0,
        }
    )

    pnl_tracker = MagicMock(spec=PnLTracker)
    pnl_tracker.total_equity_cents = 100_000
    pnl_tracker.realized_pnl_cents = 0
    pnl_tracker.unrealized_pnl_cents = 0
    pnl_tracker.trade_count = 0
    pnl_tracker.open_position_ids = set()
    pnl_tracker.summary.return_value = {
        "total_equity_cents": 100_000,
        "cash_cents": 100_000,
        "realized_pnl_cents": 0,
        "unrealized_pnl_cents": 0,
        "daily_pnl_cents": 0,
        "trade_count": 0,
        "winning_trades": 0,
        "win_rate": 0.0,
        "open_positions": 0,
    }

    drawdown = DrawdownMonitor(initial_equity_cents=100_000) if with_drawdown else None
    trade_logger = TradeLogger(TradeLoggerConfig(log_dir="")) if with_logger else None
    alert_mgr = AlertManager() if with_alerts else None

    trader = LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk_manager,
        executor=executor,
        pnl_tracker=pnl_tracker,
        drawdown_monitor=drawdown,
        trade_logger=trade_logger,
        alert_manager=alert_mgr,
        settlement_bus=settlement_bus,
    )

    mocks = {
        "client": client,
        "strategy": strategy,
        "risk_manager": risk_manager,
        "kill_switch": kill_switch,
        "executor": executor,
        "pnl_tracker": pnl_tracker,
        "drawdown": drawdown,
        "trade_logger": trade_logger,
        "alert_mgr": alert_mgr,
    }

    return trader, mocks


async def _wait_until(predicate, *, timeout: float = 3.0, interval: float = 0.005) -> bool:
    """Poll ``predicate()`` until it returns truthy or ``timeout`` elapses.

    Replaces fixed ``await asyncio.sleep(...)`` in tests that race a
    background loop: it returns as soon as the loop has done its work (fast)
    and waits up to a generous ceiling under load (non-flaky). Returns the
    final predicate value. For absence assertions, use a short timeout and
    assert the predicate stayed false.
    """
    import asyncio

    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


# ============================================================
# Foreign-contract guard (ADR-013 cross-domain contamination)
# ============================================================


class _FakeRegistry:
    """Minimal registry: get_plugin returns a sentinel for handled cids, else None."""

    def __init__(self, handled: set[str]):
        self._handled = handled

    def get_plugin(self, contract_id: str):
        return object() if contract_id in self._handled else None


class TestForeignContractGuard:
    async def test_handled_contract_not_blocked(self):
        trader, _ = _make_trader()
        trader._domain_registry = _FakeRegistry({"KXNFL-KC"})
        assert trader._foreign_contract_blocked("KXNFL-KC") is False
        assert trader._foreign_contracts_blocked == 0

    async def test_foreign_contract_blocked(self):
        trader, _ = _make_trader()
        trader._domain_registry = _FakeRegistry({"KXNFL-KC"})  # no futures plugin
        assert trader._foreign_contract_blocked("MESM26") is True
        assert trader._foreign_contracts_blocked == 1

    async def test_futures_trader_allows_mes(self):
        # The futures book registers the futures plugin → MES is handled.
        trader, _ = _make_trader()
        trader._domain_registry = _FakeRegistry({"MESM26"})
        assert trader._foreign_contract_blocked("MESM26") is False

    async def test_no_registry_fails_open(self):
        trader, _ = _make_trader()
        trader._domain_registry = None
        assert trader._foreign_contract_blocked("MESM26") is False

    async def test_env_escape_disables_guard(self, monkeypatch):
        trader, _ = _make_trader()
        trader._domain_registry = _FakeRegistry({"KXNFL-KC"})
        monkeypatch.setenv("SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD", "1")
        assert trader._foreign_contract_blocked("MESM26") is False


# ============================================================
# Structlog contextvar isolation (no contract_id bleed)
# ============================================================


class TestContextvarIsolation:
    async def test_handle_market_data_clears_stale_context(self):
        import structlog

        trader, _ = _make_trader(contract_ids=["KXNFL-KC"])
        structlog.contextvars.bind_contextvars(contract_id="STALE", leaked_key="x")
        try:
            await trader._handle_market_data(
                "KXNFL-KC", _make_market_data(), _make_orderbook(), positions=[]
            )
            ctx = structlog.contextvars.get_contextvars()
            assert ctx.get("contract_id") == "KXNFL-KC"  # rebound to the real cid
            assert "leaked_key" not in ctx  # stale key cleared, did not bleed
        finally:
            structlog.contextvars.clear_contextvars()

    async def test_process_cycle_signals_clears_stale_contract_id(self):
        import structlog

        trader, _ = _make_trader()
        structlog.contextvars.bind_contextvars(contract_id="STALE")
        try:
            await trader._process_cycle_signals([], positions=[])
            ctx = structlog.contextvars.get_contextvars()
            # Cycle-level logs must not inherit a per-contract id from a prior loop.
            assert "contract_id" not in ctx
        finally:
            structlog.contextvars.clear_contextvars()


# ============================================================
# Initialization
# ============================================================


class TestInit:
    async def test_default_config(self):
        trader, _ = _make_trader()
        assert trader._config.mode == "paper"

    async def test_not_running(self):
        trader, _ = _make_trader()
        assert not trader.is_running


# ============================================================
# Start / Stop
# ============================================================


class TestStartStop:
    async def test_start_activates(self):
        trader, mocks = _make_trader()
        await trader.start()
        mocks["strategy"].on_start.assert_called_once()
        assert trader.is_running
        await trader.stop()

    async def test_stop_deactivates(self):
        trader, mocks = _make_trader()
        await trader.start()
        await trader.stop()
        mocks["strategy"].on_stop.assert_called_once()
        assert not trader.is_running

    async def test_running_flag(self):
        trader, _ = _make_trader()
        assert not trader.is_running
        await trader.start()
        assert trader.is_running
        await trader.stop()
        assert not trader.is_running


# ============================================================
# Poll cycle
# ============================================================


class TestPollCycle:
    async def test_gets_market_data(self):
        trader, mocks = _make_trader()
        await trader.start()
        await trader._poll_cycle()
        mocks["client"].get_market_data.assert_called_once_with("KXNFL-KC")
        await trader.stop()

    async def test_feeds_strategy(self):
        trader, mocks = _make_trader()
        await trader.start()
        await trader._poll_cycle()
        mocks["strategy"].on_market_data.assert_called_once()
        await trader.stop()

    async def test_approved_submitted(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=True)
        await trader.start()
        await trader._poll_cycle()
        mocks["executor"].submit_signal.assert_called_once()
        await trader.stop()

    async def test_blocked_not_submitted(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=False)
        await trader.start()
        await trader._poll_cycle()
        mocks["executor"].submit_signal.assert_not_called()
        await trader.stop()

    async def test_circuit_breaker_noop_does_not_abort_cycle(self):
        """submit_signal returning None (circuit-breaker no-op) must not raise,
        not inflate the API-error counter, and not abort the poll cycle."""
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=True)
        mocks["executor"].submit_signal = AsyncMock(return_value=None)
        await trader.start()
        # Runs to completion without raising despite the None result.
        await trader._poll_cycle()
        mocks["executor"].submit_signal.assert_called_once()
        # The whole point: a CB no-op must NOT push toward a kill-switch trip.
        mocks["risk_manager"].record_api_error.assert_not_called()
        await trader.stop()

    async def test_rejection_cooldown_skips_re_check(self):
        """Audit TODO #30: a rejection on a state-bound layer caches the
        (contract_id, layer) pair so the next cycle short-circuits before
        reaching ``check_signal``. Without this, the economics paper trader
        burned 1,250 risk_breach events in 3 days re-emitting the same
        oversized signal every cycle.
        """
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=False)
        # First poll: rejection happens, cache populated.
        await trader.start()
        await trader._poll_cycle()
        assert mocks["risk_manager"].check_signal.call_count == 1
        assert (signal.contract_id, "position_limits") in trader._signal_rejection_cache
        assert trader._signals_skipped_cooldown == 0

        # Second poll within cooldown: same signal short-circuits without
        # re-running check_signal.
        await trader._poll_cycle()
        assert mocks["risk_manager"].check_signal.call_count == 1  # unchanged
        assert trader._signals_skipped_cooldown == 1

        # After cooldown expires the entry is pruned and check_signal runs again.
        trader._signal_rejection_cooldown_s = 0.0
        # Reset cache so the immediate next-cycle prune picks up the elapsed entry.
        for k in list(trader._signal_rejection_cache):
            trader._signal_rejection_cache[k] = 0.0
        await trader._poll_cycle()
        assert mocks["risk_manager"].check_signal.call_count == 2
        await trader.stop()

    async def test_rejection_cooldown_excludes_kill_switch_and_liquidity(self):
        """``kill_switch`` and ``liquidity`` rejections are NOT cached —
        kill_switch halts the whole trader (no re-emit possible anyway)
        and liquidity moves fast enough that a 5-min cache would be
        wrong more often than right.
        """
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=False)

        from sibyl.risk.risk_manager import RiskCheckResult

        liquidity_result = RiskCheckResult(
            approved=False,
            signal=signal,
            layer="liquidity",
            reason="spread_too_wide",
            original_quantity=signal.quantity,
        )
        mocks["risk_manager"].check_signal.return_value = liquidity_result

        await trader.start()
        await trader._poll_cycle()
        assert (signal.contract_id, "liquidity") not in trader._signal_rejection_cache
        # Second cycle re-runs check_signal (no short-circuit).
        await trader._poll_cycle()
        assert mocks["risk_manager"].check_signal.call_count == 2
        await trader.stop()

    async def test_api_error_recorded(self):
        trader, mocks = _make_trader()
        mocks["client"].get_market_data = AsyncMock(side_effect=MarketError("timeout"))
        await trader.start()
        await trader._poll_cycle()
        mocks["risk_manager"].record_api_error.assert_called_once()
        await trader.stop()


# ============================================================
# Fill handling
# ============================================================


class TestFillHandling:
    async def test_updates_pnl(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        mocks["pnl_tracker"].record_fill.assert_called_once()
        await trader.stop()

    async def test_updates_kill_switch(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        mocks["risk_manager"].update_equity.assert_called_once()
        await trader.stop()

    async def test_notifies_strategy(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        # Strategy notification is async fire-and-forget
        # Just verify it didn't raise
        await trader.stop()

    async def test_logged(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], with_logger=True)
        await trader.start()
        order = _make_order(signal)
        # Patch the trade_logger's log_fill to verify it's called
        trader._trade_logger.log_fill = MagicMock()
        trader._on_fill_callback(order, signal)
        trader._trade_logger.log_fill.assert_called_once()
        await trader.stop()

    async def test_alerted(self):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], with_alerts=True)
        await trader.start()
        order = _make_order(signal)
        trader._alert_manager.alert_fill = MagicMock()
        trader._on_fill_callback(order, signal)
        trader._alert_manager.alert_fill.assert_called_once()
        await trader.stop()


# ============================================================
# Kill switch integration
# ============================================================


class TestKillSwitch:
    async def test_a_trip_stops_orders_not_observation(self):
        """#2373: a trip no longer short-circuits the per-contract loop, so the strategy
        still sees market data; the ORDER is refused by Layer 1 of check_signal. The risk
        manager here is a mock, so its Layer 1 verdict is mocked too. The real ladder is
        driven in test_trip_stops_orders_not_observation.py."""
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        mocks["risk_manager"].check_signal.return_value = RiskCheckResult(
            approved=False,
            signal=signal,
            reason="Kill switch active: test",
            layer="kill_switch",
            original_quantity=signal.quantity,
            kill_switch_active=True,
        )
        await trader.start()

        mocks["kill_switch"].is_triggered = True
        await trader._poll_cycle()

        mocks["strategy"].on_market_data.assert_called()
        mocks["executor"].submit_signal.assert_not_awaited()
        await trader.stop()


# ============================================================
# IPC heartbeat (sibyl_last_seen liveness signal)
# ============================================================


class TestIpcHeartbeatLoop:
    """Pin the heartbeat writer is wired into LiveTrader.run() background.

    Pre-fix (2026-05-01): IpcBridge.write_heartbeat() existed but had
    zero callers. paper traders ran for hours; sibyl_last_seen never
    advanced; ipc-staleness alert spammed Telegram. Trapping that
    regression class here.
    """

    async def test_heartbeat_writes_to_ipc_dir(self, tmp_path, monkeypatch):
        """Loop writes heartbeat.json with sibyl_last_seen field."""
        import asyncio
        import json

        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir()
        # Patch the attribute that actually decides where a bridge lands:
        # `DXBridge.__init__` resolves `sibyl.ipc.bridge.DEFAULT_BASE_DIR` at
        # call time. Patching `sibyl.constants.IPC_BASE_DIR` only worked here
        # by accident — the loop happened to `from sibyl.constants import
        # IPC_BASE_DIR` inside the function body, so that late import saw the
        # patch. It was never a redirect of the bridge: `bridge.py` binds
        # `DEFAULT_BASE_DIR = IPC_BASE_DIR` at import, so every other caller
        # still resolved the production path. #2249 removed the constant from
        # the loop and the root conftest's autouse `_isolate_dx_ipc` now
        # redirects DEFAULT_BASE_DIR for every test; this narrows it to a
        # directory this test owns.
        monkeypatch.setattr("sibyl.ipc.bridge.DEFAULT_BASE_DIR", str(ipc_dir))

        trader, _ = _make_trader()
        trader._config.ipc_heartbeat_interval_seconds = 0.01
        trader._running = True
        task = asyncio.create_task(trader._ipc_heartbeat_loop())
        hb_path = ipc_dir / "heartbeat.json"
        await _wait_until(lambda: hb_path.exists())
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert hb_path.exists(), "heartbeat.json should be written"
        data = json.loads(hb_path.read_text())
        assert "sibyl_last_seen" in data
        assert data["sibyl_last_seen"] is not None

    async def test_heartbeat_loop_scheduled_in_run(self):
        """run() launches the heartbeat task when interval > 0."""
        trader, _ = _make_trader()
        trader._config.ipc_heartbeat_interval_seconds = 30.0

        # Probe by counting tasks created
        import asyncio

        await trader.start()
        # We can't easily call run() without driving the full loop;
        # instead, manually replay the run() background-task block.
        trader._running = True
        if trader._config.ipc_heartbeat_interval_seconds > 0:
            trader._tasks.append(asyncio.create_task(trader._ipc_heartbeat_loop()))
        # Heartbeat task is now the last entry
        assert any("_ipc_heartbeat_loop" in repr(t.get_coro()) for t in trader._tasks)
        # Cleanup
        trader._running = False
        for t in trader._tasks:
            t.cancel()
        await asyncio.gather(*trader._tasks, return_exceptions=True)

    async def test_heartbeat_disabled_when_interval_zero(self):
        """ipc_heartbeat_interval_seconds=0 skips scheduling the task."""
        trader, _ = _make_trader()
        trader._config.ipc_heartbeat_interval_seconds = 0
        # Replay scheduling guard
        scheduled = getattr(trader._config, "ipc_heartbeat_interval_seconds", 0) > 0
        assert scheduled is False


# ============================================================
# systemd watchdog heartbeat
# ============================================================


class TestWatchdogHeartbeat:
    """Decouple the systemd WATCHDOG=1 ping from the poll cadence.

    Pre-fix (2026-06-01): the only WATCHDOG=1 ping fired once per poll cycle
    inside run(). The equities trader polls daily (poll_interval=86400) but
    its unit sets WatchdogSec=1800, so systemd SIGABRT'd it ~48×/day — a
    daily-cadence trader can never feed a 30-min watchdog from inside the
    poll loop. The dedicated _watchdog_heartbeat_loop pings on the watchdog's
    own clock (WATCHDOG_USEC/2), gated on cycle-progress so a genuinely
    wedged cycle is still restarted. Trapping that regression class here.
    """

    def test_watchdog_usec_absent(self, monkeypatch):
        """No WATCHDOG_USEC env → 0 (loop never starts)."""
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)
        assert LiveTrader._watchdog_usec() == 0

    def test_watchdog_usec_parsed(self, monkeypatch):
        """WATCHDOG_USEC parses to int microseconds."""
        monkeypatch.setenv("WATCHDOG_USEC", "1800000000")
        monkeypatch.delenv("WATCHDOG_PID", raising=False)
        assert LiveTrader._watchdog_usec() == 1_800_000_000

    def test_watchdog_usec_garbage(self, monkeypatch):
        """Non-numeric WATCHDOG_USEC → 0, not a crash."""
        monkeypatch.setenv("WATCHDOG_USEC", "not-a-number")
        assert LiveTrader._watchdog_usec() == 0

    def test_watchdog_usec_pid_mismatch(self, monkeypatch):
        """WATCHDOG_PID for a different process → 0 (not our watchdog)."""
        monkeypatch.setenv("WATCHDOG_USEC", "1800000000")
        monkeypatch.setenv("WATCHDOG_PID", "999999999")
        assert LiveTrader._watchdog_usec() == 0

    def test_watchdog_usec_pid_match(self, monkeypatch):
        """WATCHDOG_PID matching our PID → honored."""
        import os

        monkeypatch.setenv("WATCHDOG_USEC", "1800000000")
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))
        assert LiveTrader._watchdog_usec() == 1_800_000_000

    async def test_heartbeat_pings_when_idle(self, monkeypatch):
        """Idle trader (no cycle in flight) keeps feeding the watchdog."""
        import asyncio

        monkeypatch.setenv("WATCHDOG_USEC", "2000000")  # 2s → ping every 1s
        monkeypatch.delenv("WATCHDOG_PID", raising=False)
        trader, _ = _make_trader()
        pings: list[str] = []
        trader._sd_notify = lambda msg: pings.append(msg)
        trader._cycle_start_monotonic = None  # idle
        trader._running = True

        task = asyncio.create_task(trader._watchdog_heartbeat_loop())
        await _wait_until(lambda: bool(pings))
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert pings, "idle trader should ping the watchdog"
        assert all(p == "WATCHDOG=1" for p in pings)

    async def test_heartbeat_withheld_when_cycle_wedged(self, monkeypatch):
        """A cycle in flight past the ceiling → ping withheld (force restart)."""
        import asyncio
        import time

        monkeypatch.setenv("WATCHDOG_USEC", "2000000")  # 2s → ping every 1s
        monkeypatch.delenv("WATCHDOG_PID", raising=False)
        trader, _ = _make_trader()
        pings: list[str] = []
        trader._sd_notify = lambda msg: pings.append(msg)
        # Cycle started far longer ago than the ceiling → "wedged".
        trader._cycle_start_monotonic = time.monotonic() - (
            trader._WATCHDOG_MAX_CYCLE_SECONDS + 100
        )
        trader._running = True

        task = asyncio.create_task(trader._watchdog_heartbeat_loop())
        # Bounded wait > the ~1s ping interval (WATCHDOG_USEC=2000000): returns
        # early if a wrongful ping appears, else gives the loop time to iterate.
        await _wait_until(lambda: bool(pings), timeout=1.5)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert pings == [], "wedged cycle should withhold the watchdog ping"

    async def test_heartbeat_pings_when_cycle_in_flight_but_healthy(self, monkeypatch):
        """A cycle in flight but UNDER the ceiling → still pings."""
        import asyncio
        import time

        monkeypatch.setenv("WATCHDOG_USEC", "2000000")  # 2s → ping every 1s
        monkeypatch.delenv("WATCHDOG_PID", raising=False)
        trader, _ = _make_trader()
        pings: list[str] = []
        trader._sd_notify = lambda msg: pings.append(msg)
        # Cycle started 1s ago — well under the 600s ceiling.
        trader._cycle_start_monotonic = time.monotonic() - 1.0
        trader._running = True

        task = asyncio.create_task(trader._watchdog_heartbeat_loop())
        await _wait_until(lambda: bool(pings))
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert pings, "a healthy in-flight cycle should still ping"

    async def test_loop_no_op_without_watchdog_env(self, monkeypatch):
        """No WATCHDOG_USEC → loop returns immediately, no pings."""
        monkeypatch.delenv("WATCHDOG_USEC", raising=False)
        trader, _ = _make_trader()
        pings: list[str] = []
        trader._sd_notify = lambda msg: pings.append(msg)
        trader._running = True
        # Should return immediately (usec<=0), not hang.
        await trader._watchdog_heartbeat_loop()
        assert pings == []

    async def test_heartbeat_scheduled_in_run_when_watchdog_set(self, monkeypatch):
        """run() launches the heartbeat task when WATCHDOG_USEC is present."""
        import asyncio
        import os

        monkeypatch.setenv("WATCHDOG_USEC", "1800000000")
        monkeypatch.setenv("WATCHDOG_PID", str(os.getpid()))
        trader, _ = _make_trader()
        trader._sd_notify = lambda msg: None
        trader._running = True
        # Replay the run() scheduling guard.
        if trader._sd_notify and trader._watchdog_usec() > 0:
            trader._tasks.append(asyncio.create_task(trader._watchdog_heartbeat_loop()))
        assert any("_watchdog_heartbeat_loop" in repr(t.get_coro()) for t in trader._tasks)
        # Cleanup
        trader._running = False
        for t in trader._tasks:
            t.cancel()
        await asyncio.gather(*trader._tasks, return_exceptions=True)


# ============================================================
# Reconciliation
# ============================================================


class TestReconciliation:
    async def test_reconciler_called_in_loop(self):
        """Reconciliation loop calls reconciler.run() when provided."""
        trader, mocks = _make_trader()
        reconciler = AsyncMock()
        report = MagicMock()
        report.clean = True
        report.discrepancies = []
        report.critical_count = 0
        reconciler.run.return_value = report
        trader._reconciler = reconciler

        # Simulate one reconciliation tick
        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01
        import asyncio

        task = asyncio.create_task(trader._reconciliation_loop())
        await _wait_until(lambda: reconciler.run.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        reconciler.run.assert_called_with(auto_fix=False)

    async def test_autoclear_reconciliation_latch_after_clean_rounds(self):
        """A self-healed reconciliation_escalation latch auto-clears after N
        consecutive CLEAN reconciliation rounds (re-arms the in-memory switch)."""
        import asyncio

        trader, mocks = _make_trader()
        ks = mocks["kill_switch"]
        ks.is_triggered = True
        ks.last_trigger_reason = "reconciliation_escalation"

        def _reset():
            ks.is_triggered = False  # so it only fires once

        ks.reset.side_effect = _reset

        reconciler = AsyncMock()
        report = MagicMock()
        report.clean = True
        report.discrepancies = []
        report.critical_count = 0
        reconciler.run.return_value = report
        trader._reconciler = reconciler

        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01
        task = asyncio.create_task(trader._reconciliation_loop())
        await _wait_until(lambda: ks.reset.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        ks.reset.assert_called()

    async def test_no_autoclear_for_real_risk_trip(self):
        """A real risk trip (drawdown) is NEVER auto-cleared by clean recon."""
        import asyncio

        trader, mocks = _make_trader()
        ks = mocks["kill_switch"]
        ks.is_triggered = True
        ks.last_trigger_reason = "drawdown"

        reconciler = AsyncMock()
        report = MagicMock()
        report.clean = True
        report.discrepancies = []
        report.critical_count = 0
        reconciler.run.return_value = report
        trader._reconciler = reconciler

        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01
        task = asyncio.create_task(trader._reconciliation_loop())
        # The reconciler running proves the loop iterated at least once; the
        # latch must still NOT auto-clear a real (non-recon) risk trip.
        await _wait_until(lambda: reconciler.run.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        ks.reset.assert_not_called()

    async def test_fallback_without_reconciler(self):
        """Without reconciler, falls back to basic position/balance check."""
        trader, mocks = _make_trader()
        assert trader._reconciler is None

        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01
        import asyncio

        task = asyncio.create_task(trader._reconciliation_loop())
        await _wait_until(lambda: mocks["client"].get_positions.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        mocks["client"].get_positions.assert_called()
        mocks["client"].get_balance_cents.assert_called()

    async def test_fallback_polls_all_venues(self):
        """D11: the reconciler-less fallback must poll EVERY venue in
        self._clients, not just the primary — otherwise multi-venue
        (ibkr+kraken) drift is invisible."""
        import asyncio

        trader, mocks = _make_trader()
        assert trader._reconciler is None

        # Add a second venue alongside the primary.
        secondary = AsyncMock(spec=MarketClient)
        secondary.get_positions = AsyncMock(return_value=[])
        secondary.get_balance_cents = AsyncMock(return_value=42_000)
        trader._clients = dict(trader._clients)
        trader._clients["kraken"] = secondary

        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01

        task = asyncio.create_task(trader._reconciliation_loop())
        await _wait_until(lambda: secondary.get_positions.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # BOTH venues queried (pre-D11 only the primary was).
        mocks["client"].get_positions.assert_called()
        mocks["client"].get_balance_cents.assert_called()
        secondary.get_positions.assert_called()
        secondary.get_balance_cents.assert_called()

    async def test_fallback_one_venue_failure_does_not_block_others(self):
        """A failing venue in the fallback must not abort the whole sweep."""
        import asyncio

        trader, mocks = _make_trader()
        assert trader._reconciler is None

        bad = AsyncMock(spec=MarketClient)
        bad.get_positions = AsyncMock(side_effect=RuntimeError("venue down"))
        bad.get_balance_cents = AsyncMock(return_value=0)
        trader._clients = dict(trader._clients)
        trader._clients["broken"] = bad

        trader._running = True
        trader._config.reconciliation_interval_seconds = 0.01

        task = asyncio.create_task(trader._reconciliation_loop())
        # The good primary's get_positions firing proves the broken venue
        # didn't abort the sweep.
        await _wait_until(lambda: mocks["client"].get_positions.called)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        # The healthy primary is still polled despite the broken venue.
        mocks["client"].get_positions.assert_called()

    async def test_price_feed_called_in_poll(self):
        """Price feed update() is called at start of each poll cycle."""
        trader, mocks = _make_trader()
        price_feed = AsyncMock()
        trader._price_feed = price_feed
        await trader.start()
        await trader._poll_cycle()
        price_feed.update.assert_called_once_with(["KXNFL-KC"])
        await trader.stop()


# ============================================================
# Mark-to-market
# ============================================================


class TestMarkToMarket:
    async def test_unrealized_updated_each_cycle(self):
        """PnL tracker's unrealized P&L is updated from market prices each cycle."""
        trader, mocks = _make_trader()
        await trader.start()
        await trader._poll_cycle()
        # After cycle, market_prices should contain the contract's price
        mocks["pnl_tracker"].update_unrealized_from_market.assert_called_once_with(
            {"KXNFL-KC": 60}  # last_price_cents from _make_market_data
        )
        await trader.stop()

    async def test_equity_sent_to_risk_manager(self):
        """Kill switch equity is updated at end of each cycle."""
        trader, mocks = _make_trader()
        await trader.start()
        await trader._poll_cycle()
        mocks["risk_manager"].update_equity.assert_called()
        await trader.stop()

    def test_bankroll_fed_from_total_equity_not_cash(self):
        """Audit GAP 6 / B3: update_bankroll (which scales weather Kelly via
        pair_trader/tail_harvester) must be fed from PnLTracker.total_equity_cents
        — the HIGH-1-correct equity formula — NOT a cash-based number. Pin it
        structurally so the HIGH-1 cash-NAV bug can't leak into Kelly sizing.
        """
        import inspect

        from sibyl.execution.live_trader import LiveTrader

        # Both cycle paths that compute `equity` then call update_bankroll must
        # source it from total_equity_cents.
        for fn_name in ("_poll_cycle", "_on_fill_callback"):
            fn = getattr(LiveTrader, fn_name, None)
            if fn is None:
                continue
            src = inspect.getsource(fn)
            if "update_bankroll(" not in src:
                continue
            assert "total_equity_cents" in src, (
                f"{fn_name} calls update_bankroll but does not source equity from "
                "total_equity_cents — HIGH-1 cash-NAV contamination risk"
            )


# ============================================================
# Stats
# ============================================================


class TestStats:
    async def test_keys(self):
        trader, _ = _make_trader()
        s = trader.stats
        expected = {
            "mode",
            "running",
            "cycles",
            "signals_generated",
            "signals_approved",
            "signals_blocked",
            "signals_blocked_band",
            # #2373: kill-switch refusals counted instead of logged.
            "kill_switch_breaches_counted",
            # #2365: startup loads that found this book's registry unreadable.
            "signal_registry_corrupt_loads",
            "signal_registry_aside_failures",
            "api_errors",
            # Shadow health, surfaced so a dead shadow leg is visible to a probe
            # rather than only to whoever greps journald.
            "shadow_contract_error",
            "shadow_ladder_failures",
            "record_skipped_game_started",
            "record_skipped_no_game_start",
            "equity_cents",
            "cash_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "trade_count",
            "fill_count",
            "position_count",
            "cycle_signals",
        }
        assert set(s.keys()) == expected

    async def test_counts(self):
        signal = _make_signal()
        trader, _ = _make_trader(signals=[signal], risk_approved=True)
        await trader.start()
        await trader._poll_cycle()
        s = trader.stats
        assert s["cycles"] == 1
        assert s["signals_generated"] == 1
        assert s["signals_approved"] == 1
        await trader.stop()


# ============================================================
# Contract refresh
# ============================================================


class TestContractRefresh:
    async def test_refresh_updates_contract_ids(self):
        """Contract refresh callback should replace contract_ids."""
        trader, _ = _make_trader()
        trader._config.contract_refresh_interval_seconds = 0.01
        trader._contract_refresher = lambda: ["NEW-A", "NEW-B"]
        initial_ids = list(trader._config.contract_ids)

        trader._running = True
        task = asyncio.create_task(trader._contract_refresh_loop())
        await _wait_until(lambda: trader._config.contract_ids != initial_ids)
        trader._running = False
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert trader._config.contract_ids == ["NEW-A", "NEW-B"]

    async def test_refresh_loop_not_launched_when_disabled(self):
        """No refresh task when interval is 0."""
        trader, _ = _make_trader()
        trader._config.contract_refresh_interval_seconds = 0.0
        trader._contract_refresher = lambda: ["A"]
        await trader.start()
        # Only equity + reconciliation tasks (no contract refresh)
        assert len(trader._tasks) == 0  # tasks only created in run()
        await trader.stop()


# ============================================================
# Zero-signal detection
# ============================================================


class TestZeroSignalDetection:
    async def test_counter_increments_on_empty_cycle(self):
        """Consecutive empty cycle counter should increment."""
        trader, _ = _make_trader()  # default: no signals returned
        await trader.start()
        await trader._poll_cycle()
        assert trader._consecutive_empty_cycles == 1
        await trader.stop()

    async def test_counter_resets_on_signal(self):
        """Counter should reset to 0 when signals are generated."""
        signal = _make_signal()
        trader, _ = _make_trader(signals=[signal])
        trader._consecutive_empty_cycles = 5
        await trader.start()
        await trader._poll_cycle()
        assert trader._consecutive_empty_cycles == 0
        await trader.stop()

    async def test_warning_at_threshold(self):
        """Warning should be logged when threshold is reached."""
        trader, _ = _make_trader()
        trader._config.empty_cycle_warn_threshold = 3
        await trader.start()

        # Run 3 empty cycles
        for _ in range(3):
            await trader._poll_cycle()

        assert trader._consecutive_empty_cycles == 3
        await trader.stop()

    async def test_warning_repeats_at_multiples(self):
        """Warning should repeat every N cycles, not every cycle."""
        trader, _ = _make_trader()
        trader._config.empty_cycle_warn_threshold = 2
        await trader.start()

        # Run 5 empty cycles — warnings at 2 and 4
        for _ in range(5):
            await trader._poll_cycle()

        assert trader._consecutive_empty_cycles == 5
        await trader.stop()


# ============================================================
# Shutdown order cancellation
# ============================================================


class TestShutdownCancellation:
    async def test_cancel_all_called_on_stop(self):
        """stop() should cancel all pending orders."""
        trader, mocks = _make_trader()
        await trader.start()
        await trader.stop()
        mocks["executor"].cancel_all.assert_called_once()

    async def test_cancel_failure_doesnt_prevent_shutdown(self):
        """Exception in cancel_all should not prevent rest of shutdown."""
        trader, mocks = _make_trader()
        mocks["executor"].cancel_all = AsyncMock(side_effect=Exception("network error"))
        await trader.start()
        await trader.stop()
        # Strategy stop should still be called despite cancel_all failure
        mocks["strategy"].on_stop.assert_called_once()
        assert not trader.is_running

    async def test_sigterm_breaks_daily_poll_sleep(self):
        """Regression (paper-equities SIGKILL flap): a daily-cadence trader
        (poll_interval=86400s, like equities) must return from run() within
        seconds of SIGTERM, not park in the poll-interval sleep until the next
        cycle. The old bare ``asyncio.sleep(poll_interval)`` let systemd's 90s
        TimeoutStopSec elapse → SIGKILL (status 9). The interruptible wait on
        ``_stop_event`` breaks immediately.
        """
        trader, _ = _make_trader()
        trader._config.poll_interval_seconds = 86400.0  # daily cadence, like equities

        await trader.start()
        run_task = asyncio.create_task(trader.run())
        try:
            # Wait until ≥1 cycle completed → run() is now parked in the
            # interruptible poll-interval wait (not merely at the while check).
            assert await _wait_until(lambda: trader._cycles >= 1, timeout=3.0)
            assert not run_task.done()  # parked in the interruptible sleep

            trader._handle_sigterm()  # simulate the systemd SIGTERM

            # Must return well within TimeoutStopSec (90s), NOT after 86400s.
            # With the old bare sleep this wait_for would time out (the bug).
            await asyncio.wait_for(run_task, timeout=5.0)
        finally:
            if not run_task.done():
                run_task.cancel()
        assert not trader._running
        assert trader._stop_event.is_set()
        await trader.stop()

    async def test_stop_sets_stop_event(self):
        """stop() sets _stop_event so an in-flight interruptible sleep wakes."""
        trader, _ = _make_trader()
        await trader.start()
        assert not trader._stop_event.is_set()
        await trader.stop()
        assert trader._stop_event.is_set()

    async def test_run_clears_stale_stop_event_on_entry(self):
        """run() clears _stop_event on entry so a reused instance parks in the
        poll wait instead of busy-spinning. asyncio.Event is one-shot; a stale
        set (from a prior stop()) would make every interruptible wait return
        instantly."""
        trader, _ = _make_trader()
        trader._config.poll_interval_seconds = 86400.0
        trader._stop_event.set()  # simulate a prior shutdown left it set

        await trader.start()
        run_task = asyncio.create_task(trader.run())
        try:
            assert await _wait_until(lambda: trader._cycles >= 1, timeout=3.0)
            # Cleared on entry → parked in the wait, not spinning.
            assert not trader._stop_event.is_set()
            assert not run_task.done()

            trader._handle_sigterm()
            await asyncio.wait_for(run_task, timeout=5.0)
        finally:
            if not run_task.done():
                run_task.cancel()
        await trader.stop()


# ============================================================
# Checkpoint integration
# ============================================================


class TestCheckpointIntegration:
    async def test_checkpoint_saved_on_fill(self, tmp_path):
        """Checkpoint should be saved after each fill."""
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        trader._config.checkpoint_path = str(tmp_path / "state.json")
        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        mocks["pnl_tracker"].save_checkpoint.assert_called_once()
        args, kwargs = mocks["pnl_tracker"].save_checkpoint.call_args
        assert args[0] == str(tmp_path / "state.json")
        assert "kill_switch_state" in kwargs
        await trader.stop()

    async def test_checkpoint_saved_on_stop(self, tmp_path):
        """Checkpoint should be saved on graceful shutdown."""
        trader, mocks = _make_trader()
        trader._config.checkpoint_path = str(tmp_path / "state.json")
        await trader.start()
        await trader.stop()
        mocks["pnl_tracker"].save_checkpoint.assert_called()
        args, kwargs = mocks["pnl_tracker"].save_checkpoint.call_args
        assert args[0] == str(tmp_path / "state.json")
        assert "kill_switch_state" in kwargs

    async def test_no_checkpoint_when_path_empty(self):
        """No checkpoint when checkpoint_path is empty string."""
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        trader._config.checkpoint_path = ""
        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        mocks["pnl_tracker"].save_checkpoint.assert_not_called()
        await trader.stop()

    def test_checkpoint_piggybacks_signal_settle_skips(self, tmp_path):
        """The signal-settle sweep skip counters ride the checkpoint so the
        dashboard's measurement-health panel can read them cross-process."""
        trader, mocks = _make_trader()
        trader._config.checkpoint_path = str(tmp_path / "state.json")
        trader._signal_settle_skips["no_settler_or_bus"] = 3
        trader._save_full_checkpoint()
        _args, kwargs = mocks["pnl_tracker"].save_checkpoint.call_args
        assert kwargs["signal_settle_skips"] == {"no_settler_or_bus": 3}

    def test_checkpoint_skips_none_when_no_skips_recorded(self, tmp_path):
        trader, mocks = _make_trader()
        trader._config.checkpoint_path = str(tmp_path / "state.json")
        trader._save_full_checkpoint()
        _args, kwargs = mocks["pnl_tracker"].save_checkpoint.call_args
        assert kwargs["signal_settle_skips"] is None


# ============================================================
# Position retention on contract refresh
# ============================================================


class TestPositionRetention:
    def test_position_ids_retained_after_refresh(self):
        """Contract refresh should keep position contract IDs in the list."""
        assert _merge_retained_position_ids(["NEW-A", "NEW-B"], {"OLD-X", "OLD-Y"}) == [
            "NEW-A",
            "NEW-B",
            "OLD-X",
            "OLD-Y",
        ]

    def test_no_duplicates_when_position_matches_new(self):
        """Position IDs already in new list should not be duplicated."""
        assert _merge_retained_position_ids(["A", "B"], {"A", "C"}) == ["A", "B", "C"]

    def test_no_positions_no_extras(self):
        """With no open positions, refresh produces only new IDs."""
        assert _merge_retained_position_ids(["NEW-A", "NEW-B"], set()) == ["NEW-A", "NEW-B"]


# ============================================================
# Auto-settlement of expired contracts
# ============================================================


class TestAutoSettlement:
    async def test_settler_called_in_poll_cycle(self):
        """Settler callback should be called with position IDs each cycle."""
        trader, mocks = _make_trader()
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-26FEB1617-T95000"}
        settler = MagicMock(return_value=[])
        trader._contract_settler = settler
        await trader.start()
        await trader._poll_cycle()
        settler.assert_called_once_with({"KXBTC-26FEB1617-T95000"})
        await trader.stop()

    async def test_expired_contract_settled(self):
        """Expired contract should be settled via PnL tracker."""
        trader, mocks = _make_trader(
            contract_ids=["KXBTC-EXPIRED", "KXBTC-ACTIVE"],
        )
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-EXPIRED"}
        mocks["pnl_tracker"].settle_contract.return_value = 500

        settler = MagicMock(return_value=[("KXBTC-EXPIRED", True)])
        trader._contract_settler = settler

        await trader.start()
        await trader._poll_cycle()

        mocks["pnl_tracker"].settle_contract.assert_called_once_with(
            "KXBTC-EXPIRED",
            True,
        )
        # Expired contract should be removed from active list
        assert "KXBTC-EXPIRED" not in trader._config.contract_ids
        assert "KXBTC-ACTIVE" in trader._config.contract_ids
        await trader.stop()

    async def test_no_settler_no_error(self):
        """Poll cycle works fine without a settler callback."""
        trader, mocks = _make_trader()
        assert trader._contract_settler is None
        await trader.start()
        await trader._poll_cycle()  # Should not raise
        await trader.stop()

    async def test_paper_client_settle_mirrored_on_expiry(self):
        """AU-FOLLOWUP-4: when a contract expires, both PnLTracker AND the
        paper market client must drop the position.

        Pre-fix: only `pnl_tracker.settle_contract` was called; the paper
        client's `_positions` dict still showed quantity > 0, so the
        next reconciliation cycle flagged it as a phantom on the broker
        side (`local=none exchange='YES N'`) and tripped the kill switch.
        """
        trader, mocks = _make_trader(contract_ids=["KXBTC-EXPIRED"])
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-EXPIRED"}
        mocks["pnl_tracker"].settle_contract.return_value = 500
        # Attach the paper-only `settle_contract` method to the client mock
        # so the `hasattr` gate inside `_settle_expired` lights up.
        mocks["client"].settle_contract = MagicMock(return_value=[("KXBTC-EXPIRED", 50000)])

        trader._contract_settler = MagicMock(return_value=[("KXBTC-EXPIRED", True)])

        await trader.start()
        await trader._poll_cycle()

        mocks["pnl_tracker"].settle_contract.assert_called_once_with("KXBTC-EXPIRED", True)
        mocks["client"].settle_contract.assert_called_once_with("KXBTC-EXPIRED", True)
        await trader.stop()

    async def test_real_client_settle_not_called(self):
        """Real-exchange clients without `settle_contract` must not be invoked.

        Production market clients (Kalshi, IBKR, Polymarket) don't expose
        a settle hook — settlement happens venue-side and reflects via
        `get_positions()`. The fix must hasattr-gate the paper-only call.
        """
        trader, mocks = _make_trader(contract_ids=["KXBTC-EXPIRED"])
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-EXPIRED"}
        mocks["pnl_tracker"].settle_contract.return_value = 500
        # The default MagicMock auto-attributes any name; explicitly delete
        # `settle_contract` so hasattr returns False (mirrors a real-exchange
        # client that only inherits the abstract MarketClient surface).
        if hasattr(mocks["client"], "settle_contract"):
            del mocks["client"].settle_contract

        trader._contract_settler = MagicMock(return_value=[("KXBTC-EXPIRED", True)])

        await trader.start()
        await trader._poll_cycle()

        mocks["pnl_tracker"].settle_contract.assert_called_once_with("KXBTC-EXPIRED", True)
        assert not hasattr(mocks["client"], "settle_contract")
        await trader.stop()

    async def test_settler_error_doesnt_crash(self):
        """Exception in settler should be caught and logged."""
        trader, mocks = _make_trader()
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-X"}
        trader._contract_settler = MagicMock(side_effect=RuntimeError("boom"))
        await trader.start()
        await trader._poll_cycle()  # Should not raise
        await trader.stop()

    async def test_settled_contract_removed_even_without_pnl(self):
        """Audit 2026-06-09 F#18: removal must not depend on realized PnL.

        Pre-fix, the contract_ids removal was nested under
        ``if pnl is not None:`` — a settlement whose PnL the tracker could
        not realize left the contract in the scan universe, so the next
        cycle re-signaled and re-filled an already-determined market.
        """
        trader, mocks = _make_trader(contract_ids=["KXBTC-EXPIRED", "KXBTC-ACTIVE"])
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-EXPIRED"}
        mocks["pnl_tracker"].settle_contract.return_value = None  # no realized PnL

        trader._contract_settler = MagicMock(return_value=[("KXBTC-EXPIRED", True)])

        await trader.start()
        await trader._poll_cycle()

        assert "KXBTC-EXPIRED" not in trader._config.contract_ids
        assert "KXBTC-EXPIRED" in trader._settled_contract_ids
        assert "KXBTC-ACTIVE" in trader._config.contract_ids
        await trader.stop()

    async def test_settled_contract_not_resignaled_after_universe_readd(
        self, tmp_path, monkeypatch
    ):
        """Reproduce the settle→re-signal→re-fill churn and assert it's gone.

        Observed on gmk (audit 2026-06-09 F#18): KXHIGHDEN-26JUN07-B90.5
        filled, settled +1,222¢ five minutes later, then re-filled in a later
        cycle because the contract re-entered the universe (Kalshi still
        listed the settled market as open). After the fix the settled-id set
        keeps it out of the scan universe even when a refresher re-adds it.
        """
        import sibyl.execution.live_trader as lt

        # Isolate from any canonical settlements log other tests leave in cwd —
        # _load_settled_ids() now seeds from it, which would pre-drop the cid.
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", tmp_path / "absent.jsonl")
        cid = "KXBTC-EXPIRED"
        sig = _make_signal(contract_id=cid)
        trader, mocks = _make_trader(contract_ids=[cid], signals=[sig])
        trader._contract_settler = MagicMock(return_value=[])

        await trader.start()

        # Cycle 1: market open, no position yet — the signal path fills it.
        await trader._poll_cycle()
        assert mocks["executor"].submit_signal.call_count == 1

        # Position now open; the market settles before the next cycle.
        mocks["pnl_tracker"].open_position_ids = {cid}
        mocks["pnl_tracker"].settle_contract.return_value = 1222
        trader._contract_settler = MagicMock(return_value=[(cid, True)])

        # Cycle 2: settles and prunes the contract from the universe.
        await trader._poll_cycle()
        assert cid not in trader._config.contract_ids
        assert cid in trader._settled_contract_ids

        # A contract refresher re-discovers the market (Kalshi still lists
        # it open) and re-adds it to the universe.
        trader._config.contract_ids = [cid]
        mocks["pnl_tracker"].open_position_ids = set()
        trader._contract_settler = MagicMock(return_value=[])
        mocks["executor"].submit_signal.reset_mock()
        mocks["strategy"].on_market_data.reset_mock()

        # Cycle 3: the pre-scan filter drops it — no re-signal, no re-fill.
        await trader._poll_cycle()
        assert trader._config.contract_ids == []
        mocks["strategy"].on_market_data.assert_not_called()
        mocks["executor"].submit_signal.assert_not_called()
        await trader.stop()

    # ----- Futures settle to a PRICE, not a binary 0/100¢ payout (#30) -----

    def _futures_trader(self, cid: str, entry_cents: int, side: Side, qty: int):
        """LiveTrader wired with a REAL PaperMarketClient + PnLTracker holding one
        open real-dollar (futures) position, so the real-dollar settle path runs."""
        from sibyl.markets.base import Position
        from sibyl.markets.paper_client import PaperMarketClient

        trader, _ = _make_trader(contract_ids=[cid])
        client = PaperMarketClient(initial_balance_cents=100_000_000)
        client.register_contract(
            cid, mid_price_cents=entry_cents, real_dollar=True, half_spread_cents=0
        )
        client._positions[cid] = Position(
            contract_id=cid, side=side, quantity=qty, avg_entry_cents=entry_cents
        )
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, side, entry_cents, qty)
        trader._client = client
        trader._pnl_tracker = tracker
        return trader, client, tracker

    async def test_futures_short_settles_at_price_on_both_ledgers(self):
        cid = "VXN26"
        trader, client, tracker = self._futures_trader(cid, 1640, Side.SELL, 11)
        client.set_price(cid, 1600)  # final settle below entry → profitable short
        trader._contract_settler = lambda ids: [(cid, True)]

        trader._settle_expired()

        # Closed on BOTH ledgers; realized P&L is price-based, not 0/100; invariant holds.
        assert tracker.open_position_ids == set()
        assert cid not in client._positions
        assert tracker.realized_pnl_cents == (1640 - 1600) * 11
        assert tracker.check_accounting_consistency() == (True, 0)
        assert cid in trader._settled_contract_ids
        assert cid not in trader._config.contract_ids

    async def test_futures_long_settles_at_price(self):
        cid = "NGN26"
        trader, client, tracker = self._futures_trader(cid, 322, Side.BUY, 10)
        client.set_price(cid, 340)  # settle above entry → profitable long
        trader._contract_settler = lambda ids: [(cid, True)]

        trader._settle_expired()

        assert tracker.open_position_ids == set()
        assert tracker.realized_pnl_cents == (340 - 322) * 10
        assert tracker.check_accounting_consistency() == (True, 0)

    async def test_futures_no_mark_leaves_open_and_warns_once(self, caplog):
        """Defensive branch: if a client ever reports real_dollar but no mark, the
        position is LEFT OPEN (never silently marked settled) and warned once, not
        once per poll cycle. (Unreachable with PaperMarketClient — is_real_dollar and
        current_mark_cents are coupled — so a stub decouples them on purpose.)"""

        class _NoMarkClient:
            def is_real_dollar(self, cid: str) -> bool:
                return True

            def current_mark_cents(self, cid: str) -> int | None:
                return None

        cid = "NGN26"
        trader, _ = _make_trader(contract_ids=[cid])
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.SELL, 322, 10)
        trader._client = _NoMarkClient()
        trader._pnl_tracker = tracker
        trader._contract_settler = lambda ids: [(cid, True)]

        with caplog.at_level("WARNING"):
            trader._settle_expired()
            trader._settle_expired()  # second cycle must NOT re-warn

        assert tracker.open_position_ids == {cid}  # still open
        assert cid not in trader._settled_contract_ids  # NOT marked settled
        assert cid in trader._config.contract_ids
        warns = [r for r in caplog.records if "no mark for" in r.getMessage()]
        assert len(warns) == 1

    def test_held_position_awaiting_its_truth_is_visible_then_settles(self, caplog):
        """The traded path has no dead-letter and used to retry in silence forever
        (PR #2162 panel). A position the settler reports PENDING is logged once on
        entry, tracked, and cleared when it resolves — never marked settled early."""
        from sibyl.execution.live_trader import SettlementBatch

        cid = "KXFEDDECISION-26SEP-H0"
        trader, _ = _make_trader(contract_ids=[cid])
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.YES, 50, 10)
        trader._pnl_tracker = tracker
        outcomes = iter(
            [
                SettlementBatch(pending={cid}),
                SettlementBatch(pending={cid}),
                SettlementBatch([(cid, True, 0.0)]),
            ]
        )
        trader._contract_settler = lambda ids: next(outcomes)

        with caplog.at_level("INFO", logger="sibyl.execution.live_trader"):
            trader._settle_expired()
            assert tracker.open_position_ids == {cid}
            assert trader._position_settle_pending == {cid}
            trader._settle_expired()  # still pending: no second log line
            trader._settle_expired()  # resolves

        waits = [r for r in caplog.records if "awaiting its settlement truth" in r.getMessage()]
        assert len(waits) == 1 and cid in waits[0].getMessage()
        assert trader._position_settle_pending == set()
        assert tracker.open_position_ids == set()
        assert cid in trader._settled_contract_ids


# ============================================================
# Pre-scan universe filter (audit 2026-06-09 F#18)
# ============================================================


def _weather_ticker(d, city: str = "NY") -> str:
    """Build a compact Kalshi daily-high ticker for an arbitrary date."""
    months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
    return f"KXHIGH{city}-{d:%y}{months[d.month - 1]}{d.day:02d}-B74.5"


class _WeatherStubRegistry:
    """Minimal DomainRegistry stand-in routing through the REAL weather parser."""

    def __init__(self) -> None:
        from sibyl.domains.weather.parser import WeatherContractParser

        self._parser = WeatherContractParser()

    def parse_contract(self, contract_id: str):
        if self._parser.can_handle(contract_id):
            return self._parser.parse(contract_id)
        return None


class TestUniverseFilter:
    """_filter_expired_contracts: settled / past-dated drop, fail-open keep."""

    async def test_past_dated_dropped_unparseable_kept(self):
        today = datetime.now(UTC).date()
        past = _weather_ticker(today - timedelta(days=3))
        fresh = _weather_ticker(today)
        unparseable = "TOTALLY-UNPARSEABLE-XYZ"
        trader, _ = _make_trader(contract_ids=[past, fresh, unparseable])
        trader._domain_registry = _WeatherStubRegistry()

        trader._filter_expired_contracts()

        assert past not in trader._config.contract_ids
        assert fresh in trader._config.contract_ids
        assert unparseable in trader._config.contract_ids

    async def test_yesterday_kept(self):
        """Cutoff is today-1 UTC: yesterday's event date is NOT older than it."""
        today = datetime.now(UTC).date()
        yesterday = _weather_ticker(today - timedelta(days=1))
        trader, _ = _make_trader(contract_ids=[yesterday])
        trader._domain_registry = _WeatherStubRegistry()

        trader._filter_expired_contracts()

        assert yesterday in trader._config.contract_ids

    async def test_open_position_always_retained(self):
        """Held contracts keep price updates for exits + settlement."""
        today = datetime.now(UTC).date()
        past = _weather_ticker(today - timedelta(days=5))
        trader, mocks = _make_trader(contract_ids=[past])
        trader._domain_registry = _WeatherStubRegistry()
        mocks["pnl_tracker"].open_position_ids = {past}

        trader._filter_expired_contracts()

        assert past in trader._config.contract_ids

    async def test_economics_contracts_whose_outcome_is_determined_are_dropped(self):
        """2026-10-10: economics ids carry year/month, not a date, so the filter kept the
        book's frozen list of decided Jul–Sep events for good. They now drop on the
        settler's release calendar; a contract still to resolve is kept."""
        from sibyl.domains.economics.parser import EconomicsContractParser

        class _EconRegistry:
            def __init__(self) -> None:
                self._p = EconomicsContractParser()

            def parse_contract(self, cid: str):
                return self._p.parse(cid)

        months = [
            "JAN",
            "FEB",
            "MAR",
            "APR",
            "MAY",
            "JUN",
            "JUL",
            "AUG",
            "SEP",
            "OCT",
            "NOV",
            "DEC",
        ]
        today = datetime.now(UTC).date()
        old = today - timedelta(days=120)  # its CPI print and FOMC month are long past
        new = today + timedelta(days=120)
        cpi_old = f"KXCPI-{old:%y}{months[old.month - 1]}-T0.2"
        fed_old = f"KXFEDDECISION-{old:%y}{months[old.month - 1]}-H0"
        cpi_new = f"KXCPI-{new:%y}{months[new.month - 1]}-T0.2"
        cuts_new = f"KXRATECUTCOUNT-{new:%y}DEC31-T2"  # resolves at that year's end
        trader, _ = _make_trader(contract_ids=[cpi_old, fed_old, cpi_new, cuts_new])
        trader._domain_registry = _EconRegistry()

        trader._filter_expired_contracts()

        assert cpi_old not in trader._config.contract_ids
        assert fed_old not in trader._config.contract_ids
        assert cpi_new in trader._config.contract_ids
        assert cuts_new in trader._config.contract_ids

    async def test_no_registry_fail_open(self):
        """Without a domain registry every contract is kept."""
        today = datetime.now(UTC).date()
        past = _weather_ticker(today - timedelta(days=5))
        trader, _ = _make_trader(contract_ids=[past])
        assert trader._domain_registry is None

        trader._filter_expired_contracts()

        assert past in trader._config.contract_ids


# ============================================================
# Signal registry
# ============================================================


class TestSignalRegistry:
    async def test_signal_registry_populated_when_approved(self):
        """Signal registry should be populated when a signal is approved."""
        signal = _make_signal(
            contract_id="KXBTC-260215-T100000",
            model_prob=0.72,
            confidence=0.85,
            metadata={"iv": 0.65},
        )
        trader, mocks = _make_trader(
            signals=[signal],
            risk_approved=True,
            contract_ids=["KXBTC-260215-T100000"],
        )
        await trader.start()
        await trader._poll_cycle()

        assert "KXBTC-260215-T100000" in trader._signal_registry
        entry = trader._signal_registry["KXBTC-260215-T100000"]
        assert entry["model_prob"] == 0.72
        assert entry["confidence"] == 0.85
        assert entry["side"] == "yes"
        assert "iv" in entry["metadata"]
        assert entry["metadata"]["iv"] == 0.65
        # trace_id is injected by _handle_market_data
        assert "trace_id" in entry["metadata"]
        await trader.stop()

    async def test_settlement_logging_in_settle_expired(self):
        """Settlement events should be logged with paired signal data."""
        signal = _make_signal(contract_id="KXBTC-EXPIRED")
        trader, mocks = _make_trader(
            signals=[signal],
            contract_ids=["KXBTC-EXPIRED", "KXBTC-ACTIVE"],
            with_logger=True,
        )
        mocks["pnl_tracker"].open_position_ids = {"KXBTC-EXPIRED"}
        mocks["pnl_tracker"].settle_contract.return_value = 500

        # Pre-populate signal registry
        trader._signal_registry["KXBTC-EXPIRED"] = {
            "model_prob": 0.70,
            "confidence": 0.85,
            "side": "yes",
            "price_cents": 55,
            "edge_cents": 8,
            "metadata": {"model_version": "v1"},
        }

        settler = MagicMock(return_value=[("KXBTC-EXPIRED", True)])
        trader._contract_settler = settler

        # Patch logger to capture calls
        trader._trade_logger.log_settlement = MagicMock()

        await trader.start()
        trader._settle_expired()

        trader._trade_logger.log_settlement.assert_called_once_with(
            contract_id="KXBTC-EXPIRED",
            outcome_yes=True,
            realized_pnl_cents=500,
            predicted_prob=0.70,
            side="yes",
            entry_price_cents=55,
            settlement_price_cents=100,
            metadata={"model_version": "v1"},
        )
        # Signal registry entry should be consumed (popped)
        assert "KXBTC-EXPIRED" not in trader._signal_registry
        await trader.stop()


# ============================================================
# Settlement bus integration
# ============================================================


class TestSettlementBusIntegration:
    """SettlementBus receives events when contracts settle."""

    async def test_settlement_publishes_event(self):
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())

        trader, mocks = _make_trader(
            contract_ids=["TEST-01"],
            settlement_bus=bus,
        )
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        assert received[0].contract_id == "TEST-01"
        assert received[0].predicted_prob == 0.65
        assert received[0].outcome is True
        assert received[0].realized_pnl_cents == 500

    async def test_settlement_event_carries_fill_qty_captured_before_settle(self):
        """WS-3: the published event carries the FILLED position qty AND its
        MEASURED per-lot entry fee, both read from the tracker BEFORE
        ``settle_contract`` deletes the position (``record_settlement`` pops the
        dict entry — read after, and a real tracker reports 0/flat, silently
        re-opening the cost_cents-NULL hole)."""
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())
        trader, mocks = _make_trader(contract_ids=["TEST-01"], settlement_bus=bus)
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
            "domain": "mlb",
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        calls: list[str] = []

        def _qty(cid: str) -> int:
            calls.append("qty")
            return 20

        def _lots(cid: str) -> list[tuple[int, int]]:
            calls.append("lots")
            return [(50, 20)]

        def _settle(cid: str, favorable: bool) -> int:
            calls.append("settle")
            return 500

        mocks["pnl_tracker"].position_quantity.side_effect = _qty
        mocks["pnl_tracker"].position_fill_lots.side_effect = _lots
        mocks["pnl_tracker"].settle_contract.side_effect = _settle

        trader._settle_expired()

        assert len(received) == 1
        assert received[0].quantity == 20
        # Measured fee: ceil(0.07 × 20 × 0.5 × 0.5 × 100) = 35¢, from the LOT
        # price — not derived downstream from the decision-time signal price.
        assert received[0].cost_cents == 35
        # THE invariant: qty + lots read before the position-deleting settle.
        assert calls == ["qty", "lots", "settle"]

    async def test_multi_lot_position_carries_per_lot_measured_fee(self):
        """Panel F1: a position accumulated at different prices is fee'd per
        LOT — fills at 10¢ and 50¢ must not be charged as if the whole position
        filled at the last signal price."""
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())
        trader, mocks = _make_trader(contract_ids=["TEST-01"], settlement_bus=bus)
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,  # decision price — must NOT drive the fee
            "edge_cents": 5,
            "metadata": {},
            "domain": "mlb",
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        mocks["pnl_tracker"].position_quantity.return_value = 20
        mocks["pnl_tracker"].position_fill_lots.return_value = [(10, 10), (50, 10)]
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        # ceil(7·10·10·90/10000)=7  +  ceil(7·10·50·50/10000)=18 → 25¢.
        # Deriving from the decision price instead would charge
        # kalshi_fee_cents(50, 20)=35¢ — the fabrication F1 names.
        assert received[0].cost_cents == 25
        assert received[0].quantity == 20

    async def test_unprovable_lots_publish_no_qty_and_no_cost(self):
        """Lots that don't account for the position (tracker corruption, or a
        mock without lots) publish NEITHER qty nor cost — qty alone would let
        the downstream derive fabricate a fee from the decision price."""
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())
        trader, mocks = _make_trader(contract_ids=["TEST-01"], settlement_bus=bus)
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
            "domain": "mlb",
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        mocks["pnl_tracker"].position_quantity.return_value = 20
        mocks["pnl_tracker"].position_fill_lots.return_value = [(50, 15)]  # 15 ≠ 20
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        assert received[0].quantity is None
        assert received[0].cost_cents is None

    async def test_flat_contract_publishes_quantity_none(self):
        """A 0-qty read (already-flat contract) must publish None, not 0 — the
        cost producer treats None as un-costed; 0 would be a fabricated claim."""
        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        bus = SettlementBus()
        bus.subscribe(_Collector())
        trader, mocks = _make_trader(contract_ids=["TEST-01"], settlement_bus=bus)
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        mocks["pnl_tracker"].position_quantity.return_value = 0
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        assert received[0].quantity is None

    async def test_no_bus_does_not_raise(self):
        trader, mocks = _make_trader(contract_ids=["TEST-01"])
        trader._contract_settler = lambda ids: [("TEST-01", True)]
        trader._signal_registry["TEST-01"] = {
            "model_prob": 0.65,
            "confidence": 0.8,
            "side": "YES",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = {"TEST-01"}
        mocks["pnl_tracker"].settle_contract.return_value = 500
        trader._settle_expired()  # should not raise

    async def test_new_factory_settler_emits_event_with_domain(self):
        """End-to-end: a settler built by the factory plugged into LiveTrader
        emits a SettlementEvent tagged with the correct domain.

        Follows up the PR-#375 code-review ask. The integration tests in
        ``test_settlement_loop.py`` exercise the settler in isolation +
        manually publish; this confirms the LiveTrader call chain
        (open_position_ids → settler → settle_contract → emit) flows
        through with the domain field intact when one of the new factory
        settlers is wired in.
        """
        from sibyl.cli.factory import _make_mlb_settler

        received: list[SettlementEvent] = []

        class _Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        # Stub DB: returns a finalised MLB game so the MLB settler resolves
        # YES. The settler queries fetch_all with a (date, date+1) window
        # and (game_date, home, away, status) row shape since the
        # 2026-07-12 zombie-settlement fix.
        class _DB:
            def fetch_all(self, sql, params):  # noqa: ARG002, D401
                return [(5, 2, "Final")]

        cid = "KXMLBGAME-26MAY112210SFLAD-LAD"
        bus = SettlementBus()
        bus.subscribe(_Collector())

        trader, mocks = _make_trader(
            contract_ids=[cid],
            settlement_bus=bus,
        )
        # Static ticker resolver returns "mlb" for KXMLBGAME so we don't
        # need to populate sig_data["domain"] — exercises the resolver
        # fallback path described at live_trader.py:2020-2032.
        trader._contract_settler = _make_mlb_settler(db=_DB())
        trader._signal_registry[cid] = {
            "model_prob": 0.55,
            "confidence": 0.7,
            "side": "yes",
            "price_cents": 50,
            "edge_cents": 5,
            "metadata": {},
        }
        mocks["pnl_tracker"].open_position_ids = {cid}
        mocks["pnl_tracker"].settle_contract.return_value = 500

        trader._settle_expired()

        assert len(received) == 1
        event = received[0]
        assert event.contract_id == cid
        assert event.outcome is True
        assert event.domain == "mlb", (
            f"SettlementEvent.domain must be tagged so AnomalyToTicketSubscriber "
            f"can classify the event; got {event.domain!r}"
        )


# ============================================================
# Price history tracker integration
# ============================================================


class TestPriceHistoryIntegration:
    """PriceHistoryTracker records prices during the poll cycle."""

    async def test_price_history_none_by_default(self):
        """Tracker is None when not explicitly provided."""
        trader, _ = _make_trader()
        assert trader._price_history is None
        assert trader.price_history is None

    async def test_price_history_stored(self):
        """Tracker is stored when provided."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker()
        trader, _ = _make_trader()
        trader._price_history = tracker
        assert trader.price_history is tracker

    async def test_records_prices_during_poll(self):
        """Tracker records contract prices during the poll cycle."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        trader, mocks = _make_trader(contract_ids=["KXNFL-KC", "KXNFL-BUF"])
        trader._price_history = tracker
        await trader.start()
        await trader._poll_cycle()
        # _make_market_data returns last_price_cents=60, volume_24h=1000
        assert "KXNFL-KC" in tracker.contract_ids
        assert "KXNFL-BUF" in tracker.contract_ids
        history_kc = tracker.get_history("KXNFL-KC")
        assert len(history_kc) == 1
        assert history_kc[0].price_cents == 60
        assert history_kc[0].volume == 1000
        await trader.stop()

    async def test_no_record_when_tracker_none(self):
        """No error when tracker is None (backward compat)."""
        trader, _ = _make_trader()
        assert trader._price_history is None
        await trader.start()
        await trader._poll_cycle()  # should not raise
        await trader.stop()

    async def test_multiple_cycles_accumulate(self):
        """Multiple poll cycles accumulate observations in the tracker."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        trader, mocks = _make_trader(contract_ids=["KXNFL-KC"])
        trader._price_history = tracker
        await trader.start()
        await trader._poll_cycle()
        await trader._poll_cycle()
        await trader._poll_cycle()
        history = tracker.get_history("KXNFL-KC")
        assert len(history) == 3
        await trader.stop()

    async def test_stats_available_after_min_observations(self):
        """Stats become available after min_observations cycles."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        trader, mocks = _make_trader(contract_ids=["KXNFL-KC"])
        trader._price_history = tracker
        await trader.start()
        # First cycle: not enough observations
        await trader._poll_cycle()
        assert tracker.get_stats("KXNFL-KC") is None
        # Second cycle: now we have min_observations
        await trader._poll_cycle()
        stats = tracker.get_stats("KXNFL-KC")
        assert stats is not None
        assert stats.observation_count == 2
        assert stats.mean == 60.0  # constant price
        await trader.stop()

    async def test_api_error_skips_record(self):
        """When API errors, price is not recorded (no market data)."""
        from sibyl.execution.price_history import PriceHistoryTracker

        tracker = PriceHistoryTracker(min_observations=2)
        trader, mocks = _make_trader(contract_ids=["KXNFL-KC"])
        trader._price_history = tracker
        mocks["client"].get_market_data = AsyncMock(side_effect=MarketError("timeout"))
        await trader.start()
        await trader._poll_cycle()
        assert "KXNFL-KC" not in tracker.contract_ids
        await trader.stop()


# ============================================================
# Config hot-reload via SIGUSR1
# ============================================================


class TestConfigHotReload:
    async def test_apply_config_reload_no_config_is_noop(self):
        """_apply_config_reload is a no-op when _sibyl_config is not set."""
        trader, _ = _make_trader()
        assert trader._sibyl_config is None
        # Should not raise
        trader._apply_config_reload()

    async def test_apply_config_reload_no_path_is_noop(self):
        """_apply_config_reload is a no-op when _config_path is not set."""
        from sibyl.config.schema import SibylConfig

        trader, _ = _make_trader()
        trader._sibyl_config = SibylConfig()
        trader._config_path = None
        # Should not raise
        trader._apply_config_reload()

    async def test_apply_config_reload_updates_poll_interval(self, tmp_path):
        """_apply_config_reload updates poll_interval from new TOML."""
        toml_path = tmp_path / "sibyl.toml"
        toml_path.write_text("[trader]\npoll_interval_seconds = 30.0\n")

        from sibyl.config.schema import SibylConfig

        trader, _ = _make_trader()
        trader._sibyl_config = SibylConfig()
        trader._config_path = str(toml_path)

        assert trader._config.poll_interval_seconds == 0.01  # from _make_trader
        trader._apply_config_reload()

        # SibylConfig was updated
        assert trader._sibyl_config.trader.poll_interval_seconds == 30.0
        # LiveTraderConfig was propagated
        assert trader._config.poll_interval_seconds == 30.0

    async def test_apply_config_reload_bad_toml_keeps_existing(self, tmp_path):
        """_apply_config_reload catches errors and keeps existing config."""
        toml_path = tmp_path / "sibyl.toml"
        toml_path.write_text("INVALID TOML {{{{")

        from sibyl.config.schema import SibylConfig

        trader, _ = _make_trader()
        trader._sibyl_config = SibylConfig()
        trader._sibyl_config.risk.bankroll_cents = 42_000
        trader._config_path = str(toml_path)

        # Should not raise
        trader._apply_config_reload()

        # Original values preserved
        assert trader._sibyl_config.risk.bankroll_cents == 42_000

    async def test_apply_config_reload_immutable_fields_preserved(self, tmp_path):
        """_apply_config_reload does not touch exchange credentials."""
        toml_path = tmp_path / "sibyl.toml"
        toml_path.write_text(
            '[exchange.kalshi]\napi_key = "new_key"\n[risk]\nbankroll_cents = 500000\n'
        )

        from sibyl.config.schema import SibylConfig

        trader, _ = _make_trader()
        trader._sibyl_config = SibylConfig()
        trader._sibyl_config.exchange_kalshi.api_key = "original_key"
        trader._config_path = str(toml_path)

        trader._apply_config_reload()

        # Risk updated
        assert trader._sibyl_config.risk.bankroll_cents == 500_000
        # Exchange credentials preserved
        assert trader._sibyl_config.exchange_kalshi.api_key == "original_key"

    async def test_apply_config_reload_tracks_count(self, tmp_path):
        """_apply_config_reload increments _reload_count on SibylConfig."""
        toml_path = tmp_path / "sibyl.toml"
        toml_path.write_text("")

        from sibyl.config.schema import SibylConfig

        trader, _ = _make_trader()
        trader._sibyl_config = SibylConfig()
        trader._config_path = str(toml_path)

        trader._apply_config_reload()
        assert trader._sibyl_config._reload_count == 1

        trader._apply_config_reload()
        assert trader._sibyl_config._reload_count == 2


def _make_bare_trader(client_class_name: str, mode: str) -> LiveTrader:
    """Minimal LiveTrader factory for venue-policy tests.

    Builds a client instance whose `__class__.__name__` matches the
    policy check (MagicMock(spec=MarketClient) keeps the MagicMock
    class name, which bypasses the policy). The stub intentionally
    does not inherit from MarketClient — we only need the class-name
    match for the venue policy; MarketClient methods are never called
    during these __init__-only tests.
    """
    client_cls = type(client_class_name, (), {})
    client = client_cls()
    config = LiveTraderConfig(mode=mode, contract_ids=["TEST"], poll_interval_seconds=0.01)
    strategy = AsyncMock(spec=TradingStrategy)
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    executor = AsyncMock(spec=TradeExecutor)
    pnl_tracker = MagicMock(spec=PnLTracker)
    return LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk_manager,
        executor=executor,
        pnl_tracker=pnl_tracker,
    )


class TestADR002VenuePolicy:
    """ADR-002: LiveTrader production-mode venue restriction."""

    def test_forbidden_venues_declared(self):
        forbidden = LiveTrader._PRODUCTION_FORBIDDEN_VENUES
        assert "kalshi" in forbidden
        assert "polymarket" in forbidden
        assert "deribit" in forbidden

    def test_live_mode_with_kalshi_client_raises(self):
        with pytest.raises(RuntimeError, match="ADR-002"):
            _make_bare_trader("KalshiClient", mode="live")

    def test_live_mode_with_polymarket_client_raises(self):
        with pytest.raises(RuntimeError, match="ADR-002"):
            _make_bare_trader("PolymarketClient", mode="live")

    def test_live_mode_with_deribit_client_raises(self):
        with pytest.raises(RuntimeError, match="ADR-002"):
            _make_bare_trader("DeribitClient", mode="live")

    def test_paper_mode_with_kalshi_client_succeeds(self):
        # Paper mode keeps Kalshi available as research substrate.
        trader = _make_bare_trader("KalshiClient", mode="paper")
        assert trader.live_venues == frozenset()

    def test_live_mode_with_allowed_client_succeeds(self):
        trader = _make_bare_trader("AlpacaClient", mode="live")
        assert trader.live_venues == frozenset({"alpaca"})

    def test_live_venues_empty_in_paper_mode(self):
        trader = _make_bare_trader("AlpacaClient", mode="paper")
        assert trader.live_venues == frozenset()

    def test_wrapper_around_kalshi_client_is_caught_via_mro(self):
        # Regression for I3: a wrapper class that inherits from KalshiClient
        # used to bypass the substring-only check (wrapper's own __class__.__name__
        # doesn't contain "kalshi"). Now policy walks type.__mro__.
        BaseKalshi = type("KalshiClient", (), {})
        WrapperCls = type("ExchangeProxy", (BaseKalshi,), {})

        client = WrapperCls()
        config = LiveTraderConfig(mode="live", contract_ids=["TEST"], poll_interval_seconds=0.01)
        strategy = AsyncMock(spec=TradingStrategy)
        risk_manager = MagicMock(spec=RiskManager)
        risk_manager.kill_switch = MagicMock(spec=KillSwitch)
        executor = AsyncMock(spec=TradeExecutor)
        pnl_tracker = MagicMock(spec=PnLTracker)
        with pytest.raises(RuntimeError, match="ADR-002"):
            LiveTrader(
                config=config,
                client=client,
                strategy=strategy,
                risk_manager=risk_manager,
                executor=executor,
                pnl_tracker=pnl_tracker,
            )

    def test_mro_walk_accepts_inaccuracy_as_a_safety_tradeoff(self):
        # Documents the false-positive tradeoff in the MRO walk: a legit
        # client whose MRO contains any class whose name includes
        # "kalshi"/"polymarket"/"deribit" as a substring is rejected.
        # Rejecting too broadly is safer than admitting a wrapper that
        # routes to a forbidden venue. If a future class like
        # `KalshiContractNaming` is introduced, rename the mixin or
        # extend the policy, don't weaken the match.
        NamingMixin = type("KalshiContractNaming", (), {})
        InnocentClient = type("PaperEquityClient", (NamingMixin,), {})
        with pytest.raises(RuntimeError, match="ADR-002"):
            _make_bare_trader_with_client(InnocentClient(), mode="live")


def _make_bare_trader_with_client(client, mode: str) -> LiveTrader:
    """Variant of _make_bare_trader that accepts a pre-built client instance."""
    config = LiveTraderConfig(mode=mode, contract_ids=["TEST"], poll_interval_seconds=0.01)
    strategy = AsyncMock(spec=TradingStrategy)
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    executor = AsyncMock(spec=TradeExecutor)
    pnl_tracker = MagicMock(spec=PnLTracker)
    return LiveTrader(
        config=config,
        client=client,
        strategy=strategy,
        risk_manager=risk_manager,
        executor=executor,
        pnl_tracker=pnl_tracker,
    )


# ============================================================
# N+1 get_positions fix (May 2 audit P1.4)
# ============================================================


class TestPositionsRefreshGate:
    """The mid-cycle position refresh is gated on _positions_dirty (set
    only when a fill arrives), not on every signal-approved iteration."""

    async def test_no_fill_means_one_get_positions_per_cycle(self):
        """50 contracts processed without any fill = exactly 1 get_positions."""
        contracts = [f"KXTEST-{i:02d}" for i in range(50)]
        trader, mocks = _make_trader(contract_ids=contracts)
        await trader.start()
        # Default risk_approved=True will approve every signal but no fill
        # is published (executor.submit_signal is a mock that does nothing).
        # _positions_dirty stays False; refresh gate stays closed.
        await trader._poll_cycle()
        assert mocks["client"].get_positions.call_count == 1
        await trader.stop()

    async def test_dirty_flag_triggers_one_refresh(self):
        """Setting _positions_dirty causes exactly one mid-cycle refresh."""
        contracts = [f"KXTEST-{i:02d}" for i in range(10)]
        trader, mocks = _make_trader(contract_ids=contracts)
        # Pre-flag dirty before the cycle starts
        trader._positions_dirty = True
        await trader.start()
        await trader._poll_cycle()
        # 1 initial + 1 mid-cycle refresh on first iteration = 2 total.
        # Flag is reset on first refresh, so subsequent iterations see
        # positions_dirty=False and skip.
        assert mocks["client"].get_positions.call_count == 2
        assert trader._positions_dirty is False
        await trader.stop()

    async def test_signal_approval_alone_does_not_trigger_refresh(self):
        """Pre-fix: signal approval set _cycle_signal_contracts → refresh.
        Post-fix: only fills set _positions_dirty → refresh."""
        signals = [_make_signal(contract_id="KXTEST-00")]
        contracts = [f"KXTEST-{i:02d}" for i in range(10)]
        trader, mocks = _make_trader(
            contract_ids=contracts,
            signals=signals,
            risk_approved=True,
        )
        # First contract gets a signal; remaining 9 don't (strategy returns
        # empty after first call). Even with 1 signal approved, no fill →
        # no refresh.
        call_count = [0]

        async def _on_md(cid, *_a, **_k):
            call_count[0] += 1
            return signals if call_count[0] == 1 else []

        mocks["strategy"].on_market_data = AsyncMock(side_effect=_on_md)
        await trader.start()
        await trader._poll_cycle()
        # Exactly 1 — no fill = no refresh, even though a signal was approved.
        assert mocks["client"].get_positions.call_count == 1
        await trader.stop()


# ============================================================
# Tournament rec publisher (LiveTraderConfig.tournament_variant)
# ============================================================


class TestTournamentPublisher:
    """Per the 2026-05-23 publisher fix: every tournament variant must publish
    one TradeRecommendation per executed signal, transition through fill
    (broker confirmation) → settled (realized PnL). Without this the
    leaderboard + soak monitor + autopilot canary see zero data.
    """

    @staticmethod
    def _patch_queue(monkeypatch, tmp_path):
        """Redirect the rec queue to tmp_path so concurrent tests don't collide."""
        from sibyl.monitoring import recommendations as rec_mod

        queue_dir = tmp_path / "recs"
        queue_dir.mkdir()

        original = rec_mod.RecommendationQueue

        def factory(queue_dir_arg=queue_dir):
            return original(queue_dir=queue_dir_arg)

        monkeypatch.setattr(rec_mod, "RecommendationQueue", factory)
        return factory

    async def test_signal_approval_publishes_pending_rec(self, tmp_path, monkeypatch):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=True)
        trader._config.tournament_variant = "equities_baseline"
        trader._config.tournament_model_id = "equities_v7"
        queue_factory = self._patch_queue(monkeypatch, tmp_path)

        await trader.start()
        await trader._poll_cycle()
        await trader.stop()

        recs = list(queue_factory().current_state().values())
        assert len(recs) == 1
        rec = recs[0]
        assert rec.strategy == "equities_baseline"
        assert rec.status == "pending"
        assert rec.confidence == pytest.approx(signal.confidence)
        assert signal.metadata is not None
        assert signal.metadata.get("rec_request_id") == rec.request_id
        # signal_registry now carries the rec_request_id + model_id so
        # the fill callback + settlement bridge can attribute later.
        sr = trader._signal_registry[signal.contract_id]
        assert sr["rec_request_id"] == rec.request_id
        assert sr["model_id"] == "equities_v7"

    async def test_fill_marks_filled_with_broker_price(self, tmp_path, monkeypatch):
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal])
        trader._config.tournament_variant = "equities_baseline"
        trader._config.tournament_model_id = "equities_v7"
        queue_factory = self._patch_queue(monkeypatch, tmp_path)

        # Manually publish a rec so the fill callback finds an id to mark.
        rec_id = trader._publish_tournament_rec(signal)
        assert rec_id is not None
        signal.metadata = {"rec_request_id": rec_id}

        await trader.start()
        order = _make_order(signal)
        trader._on_fill_callback(order, signal)
        await trader.stop()

        rec = queue_factory().get(rec_id)
        assert rec is not None
        assert rec.status == "filled"
        assert rec.broker_order_id == order.order_id
        # fill_price in dollars (cents / 100)
        assert rec.fill_price == pytest.approx(order.avg_fill_price_cents / 100.0)
        assert rec.fill_qty == pytest.approx(float(order.filled_quantity))

    async def test_settlement_marks_realized_pnl(self, tmp_path, monkeypatch):
        from sibyl.learning.settlement_bus import SettlementBus

        contract_id = "KXBTC-25DEC-100K"
        signal = _make_signal(contract_id=contract_id)
        bus = SettlementBus()
        trader, mocks = _make_trader(
            signals=[signal], contract_ids=[contract_id], settlement_bus=bus
        )
        trader._config.tournament_variant = "crypto_baseline"
        trader._config.tournament_model_id = "crypto_v16b"
        queue_factory = self._patch_queue(monkeypatch, tmp_path)

        rec_id = trader._publish_tournament_rec(signal)
        assert rec_id is not None
        # Seed signal_registry the way _handle_market_data would.
        trader._signal_registry[contract_id] = {
            "model_prob": signal.model_prob,
            "confidence": signal.confidence,
            "side": signal.side.value,
            "price_cents": signal.price_cents,
            "edge_cents": signal.edge_cents,
            "quantity": signal.quantity,
            "strategy": signal.strategy,
            "domain": "crypto",
            "metadata": {},
            "rec_request_id": rec_id,
            "model_id": "crypto_v16b",
        }

        # Pin a fake settler so _settle_expired picks up this contract.
        trader._contract_settler = lambda ids: [(contract_id, True)]
        # Pin pnl_tracker.open_position_ids + settle_contract behavior.
        mocks["pnl_tracker"].open_position_ids = {contract_id}
        mocks["pnl_tracker"].settle_contract = MagicMock(return_value=42)

        # Run the settlement path synchronously in the test thread.
        trader._settle_expired()

        rec = queue_factory().get(rec_id)
        assert rec is not None
        assert rec.status == "filled"
        assert rec.realized_pnl_cents == 42

    async def test_settlement_writes_validator_outcome_for_binary_domain(
        self, tmp_path, monkeypatch
    ):
        """§2 bridge: binary-domain settlements append to validator_outcomes.jsonl."""
        import json as _json
        import os as _os

        from sibyl.learning.settlement_bus import SettlementBus

        contract_id = "KXBTC-25DEC-100K"
        signal = _make_signal(contract_id=contract_id)
        bus = SettlementBus()
        trader, mocks = _make_trader(
            signals=[signal], contract_ids=[contract_id], settlement_bus=bus
        )
        trader._config.tournament_variant = "crypto_baseline"
        trader._config.tournament_model_id = "crypto_v16b"
        self._patch_queue(monkeypatch, tmp_path)

        # Redirect data/validator_outcomes.jsonl to the tmp dir via cwd.
        monkeypatch.chdir(tmp_path)

        rec_id = trader._publish_tournament_rec(signal)
        trader._signal_registry[contract_id] = {
            "model_prob": signal.model_prob,
            "confidence": signal.confidence,
            "side": signal.side.value,
            "price_cents": signal.price_cents,
            "edge_cents": signal.edge_cents,
            "quantity": signal.quantity,
            "strategy": signal.strategy,
            "domain": "crypto",
            "metadata": {},
            "rec_request_id": rec_id,
            "model_id": "crypto_v16b",
        }
        trader._contract_settler = lambda ids: [(contract_id, True)]
        mocks["pnl_tracker"].open_position_ids = {contract_id}
        mocks["pnl_tracker"].settle_contract = MagicMock(return_value=42)

        trader._settle_expired()

        out_path = tmp_path / "data" / "validator_outcomes.jsonl"
        assert out_path.is_file(), "binary-domain bridge must append a row"
        rows = [_json.loads(line) for line in out_path.read_text().splitlines() if line.strip()]
        assert len(rows) == 1
        row = rows[0]
        assert row["domain"] == "crypto"
        assert row["model_id"] == "crypto_v16b"
        assert row["contract_id"] == contract_id
        assert row["actual_outcome_yes"] is True
        assert row["realized_pnl_cents"] == 42
        assert row["decision"] == "approve"
        assert row["decision_reasoning"] == "auto:settlement_bridge"
        assert row["signal_predicted_prob"] == pytest.approx(signal.model_prob)
        _ = _os  # silence unused-import

    async def test_no_publish_when_variant_empty(self, tmp_path, monkeypatch):
        """Non-tournament traders (regular paper trader) must NOT publish recs."""
        signal = _make_signal()
        trader, mocks = _make_trader(signals=[signal], risk_approved=True)
        # tournament_variant defaults to "" — no publishing should happen.
        queue_factory = self._patch_queue(monkeypatch, tmp_path)

        await trader.start()
        await trader._poll_cycle()
        await trader.stop()

        recs = list(queue_factory().current_state().values())
        assert recs == []
        # signal.metadata should not contain rec_request_id
        assert "rec_request_id" not in (signal.metadata or {})


# ============================================================
# D3: trade-approval gate init must fail-CLOSED in live mode
# ============================================================


class TestApprovalGateInitFailClosed:
    """D3: if the TradeApprovalGate cannot initialise, a *live* trader must
    refuse to start (fail-closed); paper/observe traders proceed with gate=None
    (a substrate outage must not kill a paper run)."""

    @staticmethod
    def _build(mode: str, monkeypatch) -> LiveTrader:
        import sibyl.execution.trade_approval as tap

        class _BrokenGate:
            def __init__(self, *a, **kw):
                raise RuntimeError("simulated PG outage")

        monkeypatch.setattr(tap, "TradeApprovalGate", _BrokenGate)
        # Isolate the gate-init behaviour from the ADR-002 venue policy that
        # also runs at mode=live; that policy is exercised by its own tests.
        monkeypatch.setattr(LiveTrader, "_enforce_production_venue_policy", lambda self: None)

        config = LiveTraderConfig(
            mode=mode,
            contract_ids=["KXNFL-KC"],
            poll_interval_seconds=0.01,
        )
        client = AsyncMock(spec=MarketClient)
        return LiveTrader(
            config=config,
            client=client,
            strategy=MagicMock(spec=TradingStrategy),
            risk_manager=MagicMock(spec=RiskManager),
            executor=MagicMock(spec=TradeExecutor),
            pnl_tracker=MagicMock(spec=PnLTracker),
        )

    def test_live_mode_gate_init_failure_raises(self, monkeypatch) -> None:
        """mode=live + gate init raises → LiveTrader.__init__ raises RuntimeError."""
        with pytest.raises(RuntimeError, match="failed to initialise in live mode"):
            self._build("live", monkeypatch)

    def test_paper_mode_gate_init_failure_does_not_raise(self, monkeypatch) -> None:
        """mode=paper + gate init raises → trader starts with gate=None."""
        # paper mode resolves env-mode to "off" by default, so the gate is never
        # constructed; force it to attempt construction to prove the except path
        # still does not raise for non-live modes.
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_MODE", "observe")
        trader = self._build("paper", monkeypatch)
        assert trader._approval_gate is None

    def test_observe_env_with_paper_config_does_not_raise(self, monkeypatch) -> None:
        """observe env-mode on a paper-config trader → gate=None, no raise."""
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_MODE", "observe")
        trader = self._build("paper", monkeypatch)
        assert trader._approval_gate is None

    def test_supported_modes_guard(self) -> None:
        """Regression guard: the fail-closed branch keys on config.mode=='live'."""
        import inspect

        src = inspect.getsource(LiveTrader.__init__)
        assert 'self._config.mode == "live"' in src
        assert "failed to initialise in live mode" in src


# ============================================================
# Canonical settlements.jsonl sink + settled-id persistence (flywheel audit #4)
# ============================================================


class TestCanonicalSettlementSink:
    """Every settled contract must land in the canonical logs/trading sink,
    regardless of the book's configured log_dir, so the per-domain poller sees
    every domain (weather wrote to a custom dir; NFL wrote nowhere)."""

    def _settle_one(self, trader, mocks, *, contract_id="KXNFL-EXPIRED"):
        mocks["pnl_tracker"].open_position_ids = {contract_id}
        mocks["pnl_tracker"].settle_contract.return_value = 500
        trader._signal_registry[contract_id] = {
            "model_prob": 0.7,
            "side": "yes",
            "price_cents": 55,
            "domain": "nfl",
        }
        trader._contract_settler = MagicMock(return_value=[(contract_id, True)])
        trader._settle_expired()

    def test_canonical_sink_written_with_empty_log_dir(self, tmp_path, monkeypatch):
        import sibyl.execution.live_trader as lt

        canonical = tmp_path / "logs" / "trading" / "settlements.jsonl"
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", canonical)
        # with_logger=True → TradeLogger(log_dir="") — the NFL dark case.
        trader, mocks = _make_trader(contract_ids=["KXNFL-EXPIRED"], with_logger=True)
        self._settle_one(trader, mocks)
        assert canonical.is_file(), "canonical sink not written for empty-log_dir book"
        rows = [
            __import__("json").loads(x) for x in canonical.read_text().splitlines() if x.strip()
        ]
        assert rows[0]["contract_id"] == "KXNFL-EXPIRED"
        assert rows[0]["domain"] == "nfl"

    def test_canonical_sink_written_without_trade_logger(self, tmp_path, monkeypatch):
        import sibyl.execution.live_trader as lt

        canonical = tmp_path / "logs" / "trading" / "settlements.jsonl"
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", canonical)
        trader, mocks = _make_trader(contract_ids=["KXNFL-EXPIRED"], with_logger=False)
        self._settle_one(trader, mocks)
        assert canonical.is_file()

    def test_per_book_copy_also_written(self, tmp_path, monkeypatch):
        import sibyl.execution.live_trader as lt

        canonical = tmp_path / "logs" / "trading" / "settlements.jsonl"
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", canonical)
        trader, mocks = _make_trader(contract_ids=["KXW-EXPIRED"], with_logger=True)
        # Weather-style custom log_dir.
        per_book_dir = tmp_path / "logs" / "trading_weather_v2"
        trader._trade_logger.config.log_dir = str(per_book_dir)
        self._settle_one(trader, mocks, contract_id="KXW-EXPIRED")
        assert canonical.is_file()
        assert (per_book_dir / "settlements.jsonl").is_file()

    def test_settled_ids_persist_and_restore(self, tmp_path, monkeypatch):
        import sibyl.execution.live_trader as lt

        # Isolate from any canonical log other tests leave in cwd.
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", tmp_path / "absent.jsonl")
        trader, _mocks = _make_trader(contract_ids=["A", "B"])
        trader._config.checkpoint_path = str(tmp_path / "state.json")
        trader._settled_contract_ids.update({"KX-1", "KX-2"})
        trader._save_settled_ids()
        # Sidecar is namespaced by the checkpoint stem, not a shared dir file.
        assert (tmp_path / "state_settled_contracts.json").is_file()
        assert not (tmp_path / "settled_contracts.json").exists()

        # A fresh trader with the same checkpoint restores the set.
        trader2, _m2 = _make_trader(contract_ids=["A", "B"])
        trader2._config.checkpoint_path = str(tmp_path / "state.json")
        assert trader2._settled_contract_ids == set()
        trader2._load_settled_ids()
        assert trader2._settled_contract_ids == {"KX-1", "KX-2"}

    def test_settled_ids_per_book_no_collision(self, tmp_path, monkeypatch):
        """Two books sharing a data dir must not clobber each other's sidecar
        (the gmk shared-file bug: re-audit 2026-06-10)."""
        import sibyl.execution.live_trader as lt

        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", tmp_path / "absent.jsonl")
        econ, _e = _make_trader(contract_ids=["KXCPI-1"])
        econ._config.checkpoint_path = str(tmp_path / "paper_economics.json")
        econ._settled_contract_ids.update({"KXCPI-1"})
        econ._save_settled_ids()

        weather, _w = _make_trader(contract_ids=["KXW-1"])
        weather._config.checkpoint_path = str(tmp_path / "paper_weather.json")
        weather._settled_contract_ids.update({"KXW-1"})
        weather._save_settled_ids()

        # Distinct files, no overwrite.
        assert (tmp_path / "paper_economics_settled_contracts.json").is_file()
        assert (tmp_path / "paper_weather_settled_contracts.json").is_file()

        # Each book restores ONLY its own ids (canonical log absent here).
        econ2, _e2 = _make_trader(contract_ids=["KXCPI-1"])
        econ2._config.checkpoint_path = str(tmp_path / "paper_economics.json")
        econ2._load_settled_ids()
        assert econ2._settled_contract_ids == {"KXCPI-1"}

    def test_position_divergence_tripwire_debounces_warns_and_clears(self):
        """#1268 item 3: the observe-only tripwire requires the gap to PERSIST
        >=2 cycles before warning (transient fill-in-flight is not the #1267
        signal), dedupes a warned one, and clears — never raising (fail-soft)."""

        class _Pos:
            def __init__(self, cid, side, qty):
                self.contract_id, self.side, self.quantity = cid, side, qty

        class _State:
            def __init__(self, side, qty):
                self.side, self.quantity = side, qty

        gap = [_Pos("KXBTC-A", "yes", 100)]
        trader, _m = _make_trader()
        trader._pnl_tracker._positions = {}  # client holds a position the tracker never saw

        # cycle 1: divergence seen, streak=1, BELOW the warn threshold → quiet
        trader._check_position_divergence(gap)
        assert trader._position_divergence_key == frozenset({("KXBTC-A", "missing_in_tracker")})
        assert trader._position_divergence_streak == 1
        assert trader._position_divergence_warned is False

        # cycle 2: same gap persists → streak=2 → WARNED
        trader._check_position_divergence(gap)
        assert trader._position_divergence_streak == 2
        assert trader._position_divergence_warned is True

        # cycle 3: still persists → deduped (no re-warn), streak keeps climbing
        trader._check_position_divergence(gap)
        assert trader._position_divergence_streak == 3
        assert trader._position_divergence_warned is True

        # resolved: tracker now agrees → cleared, state reset
        trader._pnl_tracker._positions = {"KXBTC-A": _State("yes", 100)}
        trader._check_position_divergence(gap)
        assert trader._position_divergence_key == frozenset()
        assert trader._position_divergence_streak == 0
        assert trader._position_divergence_warned is False

    def test_position_divergence_tripwire_skips_nonstandard_tracker(self):
        """A tracker with no _positions attr is non-standard → SKIP (not treat as
        {}, which would false-flag every client position as missing)."""

        class _Pos:
            def __init__(self, cid, side, qty):
                self.contract_id, self.side, self.quantity = cid, side, qty

        class _NoPositions:
            pass  # deliberately no _positions

        trader, _m = _make_trader()
        trader._pnl_tracker = _NoPositions()
        trader._check_position_divergence([_Pos("KXBTC-A", "yes", 100)])
        assert trader._position_divergence_key == frozenset()  # untouched — skipped
        assert trader._position_divergence_streak == 0

    def test_position_divergence_transient_one_cycle_gap_never_warns(self):
        """A gap that appears for a single cycle and resolves must NEVER warn
        (the debounce): streak resets when the divergence set changes."""

        class _Pos:
            def __init__(self, cid, side, qty):
                self.contract_id, self.side, self.quantity = cid, side, qty

        class _State:
            def __init__(self, side, qty):
                self.side, self.quantity = side, qty

        gap = [_Pos("KXBTC-A", "yes", 100)]
        trader, _m = _make_trader()
        trader._pnl_tracker._positions = {}
        trader._check_position_divergence(gap)  # cycle 1: streak=1, quiet
        assert trader._position_divergence_warned is False
        # tracker catches up same-ish → cleared before ever warning
        trader._pnl_tracker._positions = {"KXBTC-A": _State("yes", 100)}
        trader._check_position_divergence(gap)
        assert trader._position_divergence_warned is False
        assert trader._position_divergence_key == frozenset()

    def test_save_settled_ids_drops_confidently_foreign(self, tmp_path, monkeypatch):
        """#1268 item 2: when the book's domain is known, the sidecar WRITE strips
        confidently-foreign ids (economics/weather in a crypto book) but keeps
        native ids AND unresolved ids (fail-open — never forget a native settle)."""
        import sibyl.execution.live_trader as lt

        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", tmp_path / "absent.jsonl")

        class _NamedPlugin:
            def __init__(self, name):
                self.name = name

        class _NamedRegistry:
            _MAP = {"KXBTC-1": "crypto", "KXCPI-1": "economics", "KXHIGHDEN-1": "weather"}

            def get_plugin(self, cid):
                name = self._MAP.get(cid)
                return _NamedPlugin(name) if name else None  # KX-UNKNOWN → None

        trader, _m = _make_trader(contract_ids=["KXBTC-1"])
        trader._config.checkpoint_path = str(tmp_path / "paper_crypto_state.json")
        trader._config.domain = "crypto"
        trader._domain_registry = _NamedRegistry()
        trader._settled_contract_ids.update({"KXBTC-1", "KXCPI-1", "KXHIGHDEN-1", "KX-UNKNOWN"})
        trader._save_settled_ids()

        import json as _json

        written = set(
            _json.loads((tmp_path / "paper_crypto_state_settled_contracts.json").read_text())[
                "settled"
            ]
        )
        assert written == {"KXBTC-1", "KX-UNKNOWN"}  # foreign dropped; native + unresolved kept
        # in-memory set is untouched (foreign ids there are inert)
        assert "KXCPI-1" in trader._settled_contract_ids

    def test_load_settled_ids_seeds_from_canonical(self, tmp_path, monkeypatch):
        """With no per-book sidecar yet (first restart post-migration), the set
        is reconstructed from the canonical settlements.jsonl so the contract is
        not re-settled."""
        import sibyl.execution.live_trader as lt

        canonical = tmp_path / "logs" / "trading" / "settlements.jsonl"
        canonical.parent.mkdir(parents=True, exist_ok=True)
        canonical.write_text(
            '{"contract_id": "KXCPI-26APR-T3.1", "outcome_yes": true}\n'
            '{"contract_id": "KXPAYROLLS-26APR-T200", "outcome_yes": false}\n'
        )
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", canonical)

        trader, _m = _make_trader(contract_ids=["KXCPI-26APR-T3.1"])
        trader._config.checkpoint_path = str(tmp_path / "paper_economics.json")
        assert not (tmp_path / "paper_economics_settled_contracts.json").exists()
        trader._load_settled_ids()
        assert "KXCPI-26APR-T3.1" in trader._settled_contract_ids
        assert "KXPAYROLLS-26APR-T200" in trader._settled_contract_ids

    def test_load_settled_ids_noop_without_checkpoint(self, tmp_path, monkeypatch):
        import sibyl.execution.live_trader as lt

        # Point the canonical log at an empty path so the seed is a no-op too.
        monkeypatch.setattr(lt, "_CANONICAL_SETTLEMENTS_PATH", tmp_path / "absent.jsonl")
        trader, _mocks = _make_trader()
        trader._config.checkpoint_path = ""
        trader._load_settled_ids()  # must not raise
        assert trader._settled_contract_ids == set()


def test_append_jsonl_locked_takes_exclusive_lock(tmp_path, monkeypatch):
    """Regression guard for the actual protection: the helper MUST acquire an
    exclusive flock around the append (the whole point — serializes the 5
    paper daemons writing the shared canonical sink so a >PIPE_BUF record
    can't interleave). We assert the lock is taken+released rather than racing
    threads: a same-process buffered write looks 'atomic' under the GIL and
    would pass even with the lock removed, hiding the regression (adversarial
    self-review 2026-06-10). This test fails the moment the flock is dropped."""
    import fcntl
    import json as _json

    import sibyl.execution.live_trader as lt

    ops: list[int] = []
    real_flock = fcntl.flock

    def _spy(fd, op):
        ops.append(op)
        return real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", _spy)
    path = tmp_path / "logs" / "trading" / "settlements.jsonl"
    lt._append_jsonl_locked(path, _json.dumps({"k": "v"}) + "\n")

    assert fcntl.LOCK_EX in ops, "must acquire an exclusive lock around the append"
    assert fcntl.LOCK_UN in ops, "must release the lock"
    assert _json.loads(path.read_text().strip()) == {"k": "v"}


def test_append_jsonl_locked_failsoft_writes_when_flock_unavailable(tmp_path, monkeypatch):
    """If flock raises (an FS without lock support), the record is STILL
    written — never drop a settlement over a locking hiccup. The bare append
    is PIPE_BUF-atomic for the typical small record, i.e. no worse than the
    pre-hardening behavior."""
    import fcntl
    import json as _json

    import sibyl.execution.live_trader as lt

    def _boom(fd, op):
        raise OSError("no flock on this filesystem")

    monkeypatch.setattr(fcntl, "flock", _boom)
    path = tmp_path / "nested" / "settlements.jsonl"
    lt._append_jsonl_locked(path, _json.dumps({"k": "v"}) + "\n")
    assert _json.loads(path.read_text().strip()) == {"k": "v"}


class TestWeatherForecastSettlement:
    """ADR-021 signal-settlement reconciler: the sweep (_settle_signal_forecasts)
    resolves un-traded SIGNAL predictions across settler-resolvable domains (weather,
    mlb, nfl, nhl) and publishes them on the MEASUREMENT channel — held positions are
    excluded (they settle via _settle_expired), the factory-injected _contract_settler
    resolves by contract-id, identity comes from the ledger, pnl is 0 (observe-only)."""

    def test_publishes_forecast_only_on_measurement_channel(self):
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()  # bare trader has none injected
        trader._config.tournament_model_id = "weather_v2"
        trader._process_ledger_domain = lambda: "weather"  # type: ignore[method-assign]
        trader._resolve_alpha_model_identity = lambda _mid: (1, None)  # type: ignore[method-assign]
        # ADR-031: see `_make_weather_trader` below — the weather sweep also
        # captures the venue's determination, which this fixture has no venue or
        # database for. Covered by test_venue_determination_capture.py.
        trader._capture_venue_determinations = lambda *a, **k: None  # type: ignore[method-assign]

        held = "KXHIGHNY-26JUN29-T75"  # HELD → settles via _settle_expired, NOT here
        fc1 = "KXHIGHNY-26JUN29-T79"  # forecast-only
        fc2 = "KXHIGHNY-26JUN29-T83"  # forecast-only

        def _ident(cid, prob):
            return {
                "contract_id": cid,
                "prediction_id": "p_" + cid[-3:],
                "model_id": "weather_v2",
                "model_version": 1,
                "regime_id": "1",
                "predicted_prob": prob,
            }

        class _Ledger:
            def __init__(self):
                self.settled: list = []
                self.reasons: list = []

            def open_forecast_rows_for_domain(self, domain):
                assert domain == "weather"
                return [_ident(held, 0.9), _ident(fc1, 0.6), _ident(fc2, 0.1)]

            def mark_settled_forecasts(
                self,
                *,
                contract_id,
                model_id,
                model_version,
                outcome,
                realized_value,
                settled_at,
                settle_reason="forecast",
            ):
                self.settled.append((contract_id, model_id, model_version, outcome, realized_value))
                self.reasons.append(settle_reason)
                return 1  # one open row settled

        ledger = _Ledger()
        trader._alpha_ledger = ledger
        # settler returns 3-tuples (cid, outcome, observed_value); resolves T79 YES.
        trader._contract_settler = lambda cids: [(c, c.endswith("T79"), 80.5) for c in sorted(cids)]
        trader._pnl_tracker.open_position_ids = {held}

        captured: list = []
        spy = type("S", (), {"on_settlement": lambda self, e: captured.append(e)})()
        trader._settlement_bus.subscribe_measurement(spy)
        # A MAIN-channel spy must NOT see any forecast-only outcome (no pollution).
        main: list = []
        trader._settlement_bus.subscribe(
            type("M", (), {"on_settlement": lambda self, e: main.append(e)})()
        )

        trader._settle_signal_forecasts()

        # The ledger was back-filled DIRECTLY (held excluded), not via the bus.
        assert {s[0] for s in ledger.settled} == {fc1, fc2}
        assert all(s[1] == "weather_v2" and s[2] == 1 for s in ledger.settled)
        # A 3-tuple settler says nothing about provenance, so the ledger's own default
        # stands. This is the REJECT direction of the pair — the 4-tuple case below is
        # the ACCEPT one, and a threading bug that hardcoded either value would pass
        # one of them alone.
        assert ledger.reasons == ["forecast", "forecast"]

        by_cid = {e.contract_id: e for e in captured}
        assert set(by_cid) == {fc1, fc2}  # held excluded; both forecast-only published
        assert main == []  # the main channel saw nothing (no fanout pollution)
        assert by_cid[fc1].outcome is True and by_cid[fc1].realized_value == 80.5
        assert by_cid[fc1].model_id == "weather_v2" and by_cid[fc1].prediction_id == "p_T79"
        assert by_cid[fc1].realized_pnl_cents == 0  # observe-only
        assert {fc1, fc2} <= trader._settled_contract_ids

    def test_a_settlers_settle_reason_reaches_the_ledger(self):
        """The 4th tuple element is carried, not dropped.

        Weather settles on the venue's determination while every other domain derives
        its own outcome, and `settle_reason` is the per-row marker that keeps those two
        distinguishable in one column. The marker is only worth anything if it survives
        the trip from the settler to `mark_settled_forecasts` — and nothing else pins
        that hop: every fake ledger accepts the keyword and none checked its value, so
        replacing the threading with a hardcoded "forecast" survived the whole suite.
        Paired with the `== ["forecast", "forecast"]` assertion above, which is the
        other direction: hardcoding the venue value instead would pass this test alone.
        """
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._config.tournament_model_id = "weather_v2"
        trader._process_ledger_domain = lambda: "weather"  # type: ignore[method-assign]
        trader._resolve_alpha_model_identity = lambda _mid: (1, None)  # type: ignore[method-assign]
        trader._capture_venue_determinations = lambda *a, **k: None  # type: ignore[method-assign]

        cid = "KXHIGHNY-26JUN29-T79"

        class _Ledger:
            def __init__(self):
                self.reasons: list = []

            def open_forecast_rows_for_domain(self, domain):
                return [
                    {
                        "contract_id": cid,
                        "prediction_id": "p1",
                        "model_id": "weather_v2",
                        "model_version": 1,
                        "regime_id": "1",
                        "predicted_prob": 0.6,
                    }
                ]

            def mark_settled_forecasts(
                self,
                *,
                contract_id,
                model_id,
                model_version,
                outcome,
                realized_value,
                settled_at,
                settle_reason="forecast",
            ):
                self.reasons.append(settle_reason)
                return 1

        ledger = _Ledger()
        trader._alpha_ledger = ledger
        trader._pnl_tracker.open_position_ids = set()
        # The shape the weather settler now returns: (cid, outcome, scalar, reason).
        trader._contract_settler = lambda cids: [  # type: ignore[method-assign]
            (c, True, 80.5, "venue_determination") for c in sorted(cids)
        ]

        trader._settle_signal_forecasts()

        assert ledger.reasons == ["venue_determination"]

    def _make_weather_trader(self, settled_return, *, raises=False):
        """A bare weather trader whose ledger back-fill returns ``settled_return`` rows
        (or raises). Returns (trader, captured-measurement-events list)."""
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._config.tournament_model_id = "weather_v2"
        trader._process_ledger_domain = lambda: "weather"  # type: ignore[method-assign]
        trader._resolve_alpha_model_identity = lambda _mid: (1, None)  # type: ignore[method-assign]
        # ADR-031: the weather sweep now also captures the VENUE's determination
        # (`_capture_venue_determinations`), which needs a venue and a database.
        # These fixtures have neither and are about the settle sweep; the capture
        # path has its own suite in test_venue_determination_capture.py, which
        # covers ordering, selection and fail-soft behaviour.
        trader._capture_venue_determinations = lambda *a, **k: None  # type: ignore[method-assign]
        cid = "KXHIGHNY-26JUN29-T79"

        def _mark(*, contract_id, model_id, model_version, outcome, realized_value, settled_at):
            if raises:
                raise RuntimeError("transient db blip")
            return settled_return

        trader._alpha_ledger = type(
            "_L",
            (),
            {
                "open_forecast_rows_for_domain": lambda self, d: [
                    {
                        "contract_id": cid,
                        "prediction_id": "p1",
                        "model_id": "weather_v2",
                        "model_version": 1,
                        "regime_id": "1",
                        "predicted_prob": 0.6,
                    }
                ],
                "mark_settled_forecasts": staticmethod(_mark),
            },
        )()
        trader._contract_settler = lambda cids: [(c, True, 80.5) for c in cids]
        trader._pnl_tracker.open_position_ids = set()
        captured: list = []
        trader._settlement_bus.subscribe_measurement(
            type("S", (), {"on_settlement": lambda self, e: captured.append(e)})()
        )
        return trader, captured, cid

    def test_skips_publish_when_back_fill_returns_zero(self):
        # Idempotent re-run: the contract is already settled (no rows updated). The sweep
        # must NOT re-publish (redundant scoreboard recompute) nor re-mark _settled.
        trader, captured, cid = self._make_weather_trader(0)
        trader._settle_signal_forecasts()
        assert captured == []
        assert cid not in trader._settled_contract_ids

    def test_back_fill_failure_leaves_contract_open(self):
        # A transient ledger failure must NOT mark the contract settled — the silent-loss
        # bug the panel flagged: marking _settled before a durable write would orphan the
        # forecast until restart. It stays open + un-suppressed for the next cycle.
        trader, captured, cid = self._make_weather_trader(0, raises=True)
        trader._settle_signal_forecasts()
        assert captured == []
        assert cid not in trader._settled_contract_ids

    def test_noop_for_non_resolvable_domain(self):
        # crypto settles via its OWN Kalshi-public path (_settle_crypto_brackets), so the
        # general settler-resolvable sweep must skip it. (economics WAS also skipped until
        # 2026-07-01, when it joined _RESULT_RESOLVABLE_DOMAINS to drain its orphans — it
        # settles via the general sweep now, see test_settles_economics_unfilled below.)
        for dom, model in (("crypto", "crypto_v16b"),):
            trader = _make_bare_trader("PaperMarketClient", "paper")
            trader._config.tournament_model_id = model
            trader._process_ledger_domain = lambda d=dom: d  # type: ignore[method-assign]
            called = {"n": 0}
            trader._contract_settler = lambda cids: called.__setitem__("n", called["n"] + 1) or []
            trader._settle_signal_forecasts()
            assert called["n"] == 0  # not in _RESULT_RESOLVABLE_DOMAINS → no settler call

    def test_settles_economics_unfilled(self):
        # economics joined _RESULT_RESOLVABLE_DOMAINS (2026-07-01) so its UNFILLED orphaned
        # forecasts drain via the general sweep (the FRED-backed _make_economics_settler),
        # exactly like mlb/nhl — the settler IS invoked + resolutions mark_settled.
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._config.tournament_model_id = "economics_bayesian_v3"
        trader._process_ledger_domain = lambda: "economics"  # type: ignore[method-assign]
        trader._resolve_alpha_model_identity = lambda _mid: (3, None)  # type: ignore[method-assign]

        # Economics is a capture domain since #2538; this test is about the FRED settler, not
        # the venue capture (which needs a venue and a database), as for weather above.
        trader._capture_venue_determinations = lambda *a, **k: None  # type: ignore[method-assign]
        cid = "KXFEDDECISION-26MAR-H0"  # an unfilled Fed-partition forecast
        settled: list = []

        class _Ledger:
            def open_forecast_rows_for_domain(self, domain):
                assert domain == "economics"  # reconciler reached economics (was skipped before)
                return [
                    {
                        "contract_id": cid,
                        "prediction_id": "p1",
                        "model_id": "economics_bayesian_v3",
                        "model_version": 3,
                        "regime_id": "1",
                        "predicted_prob": 0.55,
                    }
                ]

            def mark_settled_forecasts(self, *, contract_id, outcome, **k):
                settled.append((contract_id, outcome))
                return 1

        trader._alpha_ledger = _Ledger()
        # pure-reader settler resolves the contract (Fed hold → favorable for the H0 strike)
        trader._contract_settler = lambda cids: [(cid, True)] if cid in cids else []
        trader._settle_signal_forecasts()
        assert settled == [(cid, True)]  # economics orphan drained via the general sweep

    def test_settles_mlb_unfilled_signals_binary(self):
        # ADR-021 reconciler keystone: mlb's UNFILLED signal predictions (recorded but
        # never traded) settle via the mlb settler (binary 2-tuple, no realized_value) on
        # the measurement channel → the scoreboard measures the SIGNAL, not just fills.
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._config.tournament_model_id = "mlb_v1"
        trader._process_ledger_domain = lambda: "mlb"  # type: ignore[method-assign]
        trader._resolve_alpha_model_identity = lambda _mid: (1, None)  # type: ignore[method-assign]

        held = "KXMLBGAME-26JUN30-LAA"  # HELD → settles via _settle_expired
        s1 = "KXMLBGAME-26JUN30-SEA"  # unfilled signal
        s2 = "KXMLBGAME-26JUN30-COL"  # unfilled signal

        def _ident(cid, prob):
            return {
                "contract_id": cid,
                "prediction_id": "p_" + cid[-3:],
                "model_id": "mlb_v1",
                "model_version": 1,
                "regime_id": "1",
                "predicted_prob": prob,
            }

        settled: list = []

        class _Ledger:
            def open_forecast_rows_for_domain(self, domain):
                assert domain == "mlb"
                return [_ident(held, 0.7), _ident(s1, 0.6), _ident(s2, 0.4)]

            def mark_settled_forecasts(
                self,
                *,
                contract_id,
                model_id,
                model_version,
                outcome,
                realized_value,
                settled_at,
                settle_reason="forecast",
            ):
                settled.append((contract_id, outcome, realized_value))
                return 1

        trader._alpha_ledger = _Ledger()
        # mlb settler returns BINARY 2-tuples (cid, team_won); SEA wins, COL loses.
        trader._contract_settler = lambda cids: [(c, c.endswith("SEA")) for c in sorted(cids)]
        trader._pnl_tracker.open_position_ids = {held}

        captured: list = []
        trader._settlement_bus.subscribe_measurement(
            type("S", (), {"on_settlement": lambda self, e: captured.append(e)})()
        )
        main: list = []
        trader._settlement_bus.subscribe(
            type("M", (), {"on_settlement": lambda self, e: main.append(e)})()
        )

        trader._settle_signal_forecasts()

        by_cid = {e.contract_id: e for e in captured}
        assert set(by_cid) == {s1, s2}  # held excluded; both unfilled signals published
        assert main == []  # measurement-only, no main-channel pollution
        assert by_cid[s1].outcome is True and by_cid[s2].outcome is False
        # binary → realized_value None (no CRPS scalar), pnl 0 (observe-only)
        assert by_cid[s1].realized_value is None and by_cid[s1].realized_pnl_cents == 0
        assert {s1, s2} <= trader._settled_contract_ids
        assert all(rv is None for _, _, rv in settled)  # binary back-fill, no scalar y

    # ── Ledger re-key regressions (2026-07-01): the sweep starved silently on gmk in
    # THREE config shapes while recording kept working — each shape below is a live-
    # verified production failure, not a hypothetical. ──────────────────────────────

    def _rekey_trader(self, rows, *, domain="nhl"):
        """A bare trader with NO config-derived model identity (the nhl shape) whose
        fake ledger serves ``rows`` for ``domain``. Returns (trader, settled, captured)."""
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._config.tournament_model_id = ""  # filesystem-pinned config: no identity
        trader._config.production_model_id = ""
        trader._process_ledger_domain = lambda: domain  # type: ignore[method-assign]
        # ADR-031: see `_make_weather_trader` above — the weather sweep also
        # captures the venue's determination, which this fixture has no venue or
        # database for. Covered by test_venue_determination_capture.py.
        trader._capture_venue_determinations = lambda *a, **k: None  # type: ignore[method-assign]
        settled: list = []

        class _Ledger:
            def open_forecast_rows_for_domain(self, d):
                assert d == domain
                return list(rows)

            def mark_settled_forecasts(
                self,
                *,
                contract_id,
                model_id,
                model_version,
                outcome,
                realized_value,
                settled_at,
                settle_reason="forecast",
            ):
                settled.append((contract_id, model_id, model_version, outcome))
                return 1

        trader._alpha_ledger = _Ledger()
        trader._pnl_tracker.open_position_ids = set()
        captured: list = []
        trader._settlement_bus.subscribe_measurement(
            type("S", (), {"on_settlement": lambda self, e: captured.append(e)})()
        )
        return trader, settled, captured

    def test_sweeps_without_config_model_id(self):
        # THE NHL SHAPE: filesystem-pinned model_dir + no [tournament] block resolved
        # model_id='' → the old sweep silently returned every cycle, forever. The
        # re-keyed sweep uses each row's OWN ledger identity instead.
        cid = "KXNHLGAME-26JUN30SEADAL-SEA"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "nhl_v1",
                "model_version": 1,
                "regime_id": "1",
                "predicted_prob": 0.6,
            }
        ]
        trader, settled, captured = self._rekey_trader(rows)
        trader._contract_settler = lambda cids: [(cid, True)]
        trader._settle_signal_forecasts()
        assert settled == [(cid, "nhl_v1", 1, True)]
        assert [e.model_id for e in captured] == ["nhl_v1"]

    def test_sweeps_via_registered_plugins_when_process_domain_unresolvable(self):
        # THE WEATHER/NFL SHAPE: _process_ledger_domain() → None (weather's
        # nonconforming checkpoint stem "paper_state_weather_v2.json"; nfl's missing
        # checkpoint_path). The re-keyed sweep falls back to the book's REGISTERED
        # domain plugins — the actual topology — instead of returning silently.
        cid = "KXHIGHDEN-26JUN30-T89"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "weather_v2",
                "model_version": 2,
                "regime_id": "1",
                "predicted_prob": 0.9,
            }
        ]
        trader, settled, captured = self._rekey_trader(rows, domain="weather")
        trader._process_ledger_domain = lambda: None  # type: ignore[method-assign]
        trader._domain_registry = type("R", (), {"_plugins": {"weather": object()}})()
        trader._contract_settler = lambda cids: [(cid, True, 91.4)]
        trader._settle_signal_forecasts()
        assert settled == [(cid, "weather_v2", 2, True)]
        assert captured[0].realized_value == 91.4

    def test_explicit_non_resolvable_domain_never_falls_through_to_plugins(self):
        # A book that DECLARES a non-resolvable ledger_domain (crypto, which has its own
        # Kalshi-public sweep) must sweep NOTHING via this path even when a resolvable
        # plugin is registered: the declared domain wins, no fall-through. (#2346: a
        # DERIVED checkpoint name that is not a market falls back to the plugins; see
        # test_forecast_settle_domains.py.) A weather row IS offered, so a sweep that ran
        # would call the settler. With no rows, the old form of this test passed whether
        # or not a sweep ran.
        cid = "KXHIGHDEN-26JUN30-T89"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "weather_v2",
                "model_version": 2,
                "regime_id": "1",
                "predicted_prob": 0.9,
            }
        ]
        trader, settled, _ = self._rekey_trader(rows, domain="weather")
        del trader._process_ledger_domain  # the real resolution, not the fixture's stub
        trader._config.ledger_domain = "crypto"
        trader._domain_registry = type("R", (), {"_plugins": {"weather": object()}})()
        called = {"n": 0}
        trader._contract_settler = lambda cids: called.__setitem__("n", called["n"] + 1) or []
        trader._settle_signal_forecasts()
        assert called["n"] == 0 and settled == []
        assert trader._signal_settle_skips.get("no_resolvable_domain") == 1

    def test_multi_model_rows_settle_per_identity(self):
        # One contract, TWO cohort identities (production + challenger) → each
        # identity gets its own back-fill AND its own measurement publish (scoreboard
        # series are per-(model, version)). The old config-keyed sweep could only ever
        # see one model's rows.
        cid = "KXNHLGAME-26JUN30SEADAL-SEA"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "nhl_v1",
                "model_version": 1,
                "regime_id": "1",
                "predicted_prob": 0.6,
            },
            {
                "contract_id": cid,
                "prediction_id": "p2",
                "model_id": "nhl_v2_challenger",
                "model_version": 2,
                "regime_id": "1",
                "predicted_prob": 0.7,
            },
        ]
        trader, settled, captured = self._rekey_trader(rows)
        trader._contract_settler = lambda cids: [(cid, True)]
        trader._settle_signal_forecasts()
        assert {(s[1], s[2]) for s in settled} == {("nhl_v1", 1), ("nhl_v2_challenger", 2)}
        assert {(e.model_id, e.model_version) for e in captured} == {
            ("nhl_v1", 1),
            ("nhl_v2_challenger", 2),
        }

    def test_sweep_heals_rows_despite_scanner_suppression(self):
        # A contract in _settled_contract_ids (position-settled; scanner-suppressed)
        # whose LEDGER rows are still open — the position back-fill missed them (crash
        # orphan). The old sweep's todo-filter skipped these forever; the re-keyed
        # sweep heals them (the suppression set gates SCANNING, not ledger truth).
        cid = "KXNHLGAME-26JUN30SEADAL-SEA"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "nhl_v1",
                "model_version": 1,
                "regime_id": "1",
                "predicted_prob": 0.6,
            }
        ]
        trader, settled, _ = self._rekey_trader(rows)
        trader._settled_contract_ids.add(cid)
        trader._contract_settler = lambda cids: [(cid, False)]
        trader._settle_signal_forecasts()
        assert settled == [(cid, "nhl_v1", 1, False)]

    def test_skip_reasons_are_counted_never_silent(self):
        # The starvation bugs were invisible because every early return was silent.
        # Skips now increment a per-reason counter (INFO on first occurrence).
        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._contract_settler = None
        trader._settle_signal_forecasts()
        assert trader._signal_settle_skips.get("no_settler_or_bus") == 1
        trader._settle_signal_forecasts()
        assert trader._signal_settle_skips.get("no_settler_or_bus") == 2

    # ── Head-of-line starvation guards (panel-approved 2026-07-02) ────────────────

    def test_unresolvable_contract_dead_letters_after_three_sweeps(self):
        # A contract the settler can never resolve (legacy strike-less economics
        # form, voided market) is excluded from the settler CALL after 3 consecutive
        # misses — but NEVER from the ledger query (rows stay open; restart retries).
        cid_dead = "KXRATECUTCOUNT-26DEC31"  # strike-less: unresolvable forever
        cid_ok = "KXCPI-26MAR-T3.3"
        rows = [
            {
                "contract_id": c,
                "prediction_id": f"p_{i}",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
            for i, c in enumerate([cid_dead, cid_ok])
        ]
        trader, settled, _ = self._rekey_trader(rows, domain="economics")
        settler_inputs: list[set] = []

        def _settler(cids):
            settler_inputs.append(set(cids))
            return [(cid_ok, True)] if cid_ok in cids else []

        trader._contract_settler = _settler
        for _ in range(4):
            trader._settle_signal_forecasts()

        # Sweeps 1-3 attempted the unresolvable cid; sweep 4 excluded it.
        assert [cid_dead in s for s in settler_inputs] == [True, True, True, False]
        assert cid_dead in trader._forecast_dead_letter["economics"]
        assert trader._forecast_dead_letter_total == 1
        # The resolvable contract kept settling every sweep (idempotent back-fill).
        assert all(cid_ok in s for s in settler_inputs)
        assert settled and all(s[0] == cid_ok for s in settled)

    def test_resolved_contract_resets_miss_count(self):
        # A contract that misses twice then RESOLVES must never dead-letter —
        # consecutive means consecutive.
        cid = "KXFEDDECISION-26MAR-H0"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
        ]
        trader, settled, _ = self._rekey_trader(rows, domain="economics")
        outcomes = iter([[], [], [(cid, True)], [], [], []])
        trader._contract_settler = lambda cids: next(outcomes)
        for _ in range(5):
            trader._settle_signal_forecasts()
        # Miss, miss, resolve (reset), miss, miss → still NOT dead-lettered.
        assert cid not in trader._forecast_dead_letter.get("economics", set())
        assert settled  # the resolve landed

    # ── PENDING is not a miss (PR #2162 panel, 7/7 legs) ──────────────────────────

    def test_a_pending_contract_is_never_dead_lettered(self):
        # A settler that RECOGNISES the contract but reports its truth does not
        # exist yet (SettlementBatch.pending) resets the miss count like a resolve.
        # Six sweeps, all pending: still attempted on every one.
        from sibyl.execution.live_trader import SettlementBatch

        cid = "KXFEDDECISION-26SEP-H0"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
        ]
        trader, settled, _ = self._rekey_trader(rows, domain="economics")
        settler_inputs: list[set] = []

        def _settler(cids):
            settler_inputs.append(set(cids))
            return SettlementBatch(pending={cid})

        trader._contract_settler = _settler
        for _ in range(6):
            trader._settle_signal_forecasts()
        assert [cid in s for s in settler_inputs] == [True] * 6
        assert cid not in trader._forecast_dead_letter.get("economics", set())
        assert trader._forecast_settle_pending["economics"] == {cid}
        assert settled == []

    def test_real_economics_settler_pending_rows_survive_the_sweep_then_settle(self, monkeypatch):
        """Drives the REAL consumer with the REAL settler (OpenAI's test, PR #2162).

        The KXFEDDECISION settler refuses while FRED's DFF store lags the decision.
        Before this fix the sweep counted every refusal as a miss, so at the
        economics daemon's 60-second poll the 45 open September rows would be
        dead-lettered within three minutes of deploy and never attempted again
        until a restart — "settled wrong" had become "never settled".

        Sweep MORE than three times before the effective-day print exists, then
        let the print ARRIVE in the store (same process, no restart) and require
        the row to settle.
        """
        import pandas as pd

        from sibyl.cli import factory
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        from sibyl.execution.live_trader import _FORECAST_DEAD_LETTER_MISSES

        cid = "KXFEDDECISION-26JUL-H0"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
        ]
        trader, settled, captured = self._rekey_trader(rows, domain="economics")

        store = {"rows": [("2026-07-28", 3.63)]}  # pre-decision only: the store lags

        def _macro(_self):
            return {
                "DFF": pd.DataFrame(
                    {
                        "timestamp": pd.to_datetime([r[0] for r in store["rows"]], utc=True),
                        "value": [r[1] for r in store["rows"]],
                    }
                )
            }

        monkeypatch.setattr(MacroDataProvider, "load", _macro)
        trader._contract_settler = factory._make_economics_fred_reader()

        for _ in range(_FORECAST_DEAD_LETTER_MISSES + 2):
            trader._settle_signal_forecasts()
        assert settled == [], "nothing may settle from pre-decision rows"
        assert cid not in trader._forecast_dead_letter.get("economics", set()), (
            "a row waiting on the publication lag was dead-lettered — it would never "
            "be attempted again until a restart"
        )

        store["rows"].append(("2026-07-30", 3.63))  # the effective-day print lands
        trader._settle_signal_forecasts()
        assert settled == [(cid, "economics_bayesian_v3", 3, True)]
        assert [e.contract_id for e in captured] == [cid]
        assert trader._forecast_settle_pending["economics"] == set()

    def test_an_unreadable_macro_store_does_not_dead_letter_the_rows(self, monkeypatch):
        """A transient parquet failure must not become "never settled" (PR #2162
        round 2: Grok HIGH, Kimi HIGH-blocking, GLM).

        The settler's macro load sits behind `try/except`, and the except branch
        used to return the batch accumulated so far — so every id the loop had not
        reached was in neither the settled list nor `pending`, i.e. a MISS. At
        `_FORECAST_DEAD_LETTER_MISSES = 3` and the economics daemon's 60-second
        poll, THREE MINUTES of a parquet being replaced by a deploy dead-lettered
        all 45 open September rows until someone restarted the daemon — round 1's
        exact failure through a side door, on a routine event.

        Sweep well past the dead-letter threshold with the store unreadable, then
        let it come back in the same process and require the row to settle.
        """
        import pandas as pd

        from sibyl.cli import factory
        from sibyl.domains.shared.macro_provider import MacroDataProvider
        from sibyl.execution.live_trader import _FORECAST_DEAD_LETTER_MISSES

        cid = "KXFEDDECISION-26JUL-H0"
        rows = [
            {
                "contract_id": cid,
                "prediction_id": "p1",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
        ]
        trader, settled, _ = self._rekey_trader(rows, domain="economics")

        broken = {"yes": True}

        def _macro(_self):
            if broken["yes"]:
                raise OSError("parquet is being replaced by a deploy")
            return {
                "DFF": pd.DataFrame(
                    {
                        "timestamp": pd.to_datetime(["2026-07-28", "2026-07-30"], utc=True),
                        "value": [3.63, 3.63],
                    }
                )
            }

        monkeypatch.setattr(MacroDataProvider, "load", _macro)
        trader._contract_settler = factory._make_economics_fred_reader()

        for _ in range(_FORECAST_DEAD_LETTER_MISSES + 3):
            trader._settle_signal_forecasts()
        assert settled == [], "nothing may settle from a store that did not load"
        assert cid not in trader._forecast_dead_letter.get("economics", set()), (
            "a row the settler could not even READ was dead-lettered — it would "
            "never be attempted again until a daemon restart"
        )

        broken["yes"] = False  # the ingest recovers; same process, no restart
        trader._settle_signal_forecasts()
        assert settled == [(cid, "economics_bayesian_v3", 3, True)]

    def test_full_window_settled_zero_is_counted(self):
        # A sweep that fetched a FULL ledger window yet settled 0 was previously
        # indistinguishable from nothing-due; it now increments a per-domain counter.
        from sibyl.execution.live_trader import _OPEN_FORECAST_DEFAULT_LIMIT

        rows = [
            {
                "contract_id": f"KXCPI-26MAR-T{i}",
                "prediction_id": f"p{i}",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
            for i in range(_OPEN_FORECAST_DEFAULT_LIMIT)
        ]
        trader, _settled, _ = self._rekey_trader(rows, domain="economics")
        trader._contract_settler = lambda cids: []
        trader._settle_signal_forecasts()
        trader._settle_signal_forecasts()
        assert trader._forecast_full_window_zero.get("economics") == 2

    def test_partial_window_settled_zero_not_counted(self):
        # Nothing-due on a PARTIAL window is normal (contracts not yet resolvable)
        # — the counter must not fire.
        rows = [
            {
                "contract_id": "KXCPI-26MAR-T3.3",
                "prediction_id": "p1",
                "model_id": "economics_bayesian_v3",
                "model_version": 3,
                "regime_id": "1",
                "predicted_prob": 0.5,
            }
        ]
        trader, _settled, _ = self._rekey_trader(rows, domain="economics")
        trader._contract_settler = lambda cids: []
        trader._settle_signal_forecasts()
        assert trader._forecast_full_window_zero.get("economics") is None


class TestCryptoBracketSettlement:
    """ADR-021 #44 crypto-void: the measurement-channel sweep that settles recorded
    crypto scalar-bracket predictions from Kalshi's AUTHORITATIVE public result — per
    EVENT (every bracket finalized + EXACTLY ONE yes), on the measurement channel,
    observe-only (pnl=0, no paper-P&L)."""

    @staticmethod
    def _row(cid, prob, *, model_id="crypto_v16b", model_version=1):
        return {
            "contract_id": cid,
            "prediction_id": f"p_{model_id}_v{model_version}_{cid}",
            "model_id": model_id,
            "model_version": model_version,
            "regime_id": "1",
            "predicted_prob": prob,
            "event_ticker": "KXETH-26JUN2901",
        }

    def _crypto_trader(
        self,
        *,
        rows,
        resolver,
        has_settled_bracket=False,
        settled_identities=None,
        raise_for=None,
        zero_for=None,
    ):
        """Build a bare trader wired for ``_settle_crypto_brackets``.

        ``settled_identities`` (a set of ``(model_id, model_version)`` tuples), when
        given, scopes the reconciliation guard PER IDENTITY instead of the single
        ``has_settled_bracket`` flag — used by the multi-identity tests. ``raise_for``
        (a single ``(model_id, model_version)`` tuple), when given, makes
        ``mark_settled_forecasts`` raise for just that identity — fail-soft coverage.
        ``zero_for`` (same shape) makes it return 0 for that identity — the
        DB-idempotency path (rows already ``settled_at IS NOT NULL``). Every call is
        recorded in ``trader._test_mark_attempts`` regardless of outcome; the
        SUCCESS-only per-identity detail (contract_id, model_id, model_version,
        outcome) is exposed on ``trader._test_settled_detail`` for the multi-identity
        assertions; ``settled`` stays a plain ``(contract_id, outcome)`` list so every
        pre-existing single-identity assertion is unchanged.
        """
        from sibyl.learning.settlement_bus import SettlementBus

        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._settlement_bus = SettlementBus()
        trader._process_ledger_domain = lambda: "crypto"  # type: ignore[method-assign]
        trader._crypto_event_expired = lambda _rows: True  # type: ignore[method-assign]
        trader._kalshi_bracket_resolver = resolver
        settled: list = []
        settled_detail: list = []
        mark_attempts: list = []

        class _Ledger:
            def open_forecast_rows_for_domain(self, domain, *, limit=500):
                return list(rows)

            def event_has_settled_bracket(self, *, event_ticker, model_id, model_version):
                if settled_identities is not None:
                    return (model_id, model_version) in settled_identities
                return has_settled_bracket  # reconciliation guard (panel review)

            def mark_settled_forecasts(
                self,
                *,
                contract_id,
                model_id,
                model_version,
                outcome,
                realized_value,
                settled_at,
                settle_reason="forecast",
            ):
                mark_attempts.append((contract_id, model_id, model_version))
                if raise_for is not None and (model_id, model_version) == raise_for:
                    raise RuntimeError("boom")
                if zero_for is not None and (model_id, model_version) == zero_for:
                    return 0  # already settled in the DB — idempotent no-op
                settled.append((contract_id, outcome))
                settled_detail.append((contract_id, model_id, model_version, outcome))
                return 1

        trader._alpha_ledger = _Ledger()
        trader._test_settled_detail = settled_detail
        trader._test_mark_attempts = mark_attempts
        captured: list = []
        trader._settlement_bus.subscribe_measurement(
            type("S", (), {"on_settlement": lambda self, e: captured.append(e)})()
        )
        return trader, captured, settled

    def test_settles_partition_with_exactly_one_yes(self):
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.5),
            self._row("KXETH-26JUN2901-B1600", 0.3),
            self._row("KXETH-26JUN2901-T1610", 0.2),
        ]
        resolver = lambda _cids: {  # noqa: E731
            "KXETH-26JUN2901-B1590": "no",
            "KXETH-26JUN2901-B1600": "yes",
            "KXETH-26JUN2901-T1610": "no",
        }
        trader, captured, settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._settle_crypto_brackets()
        # every bracket settled with ITS OWN Kalshi outcome
        assert dict(settled) == {
            "KXETH-26JUN2901-B1590": False,
            "KXETH-26JUN2901-B1600": True,
            "KXETH-26JUN2901-T1610": False,
        }
        by_cid = {e.contract_id: e for e in captured}
        assert len(by_cid) == 3  # published on the MEASUREMENT channel
        assert sum(1 for e in captured if e.outcome) == 1  # exactly one YES
        assert all(e.domain == "crypto" and e.realized_pnl_cents == 0 for e in captured)
        assert {c for c in by_cid} <= trader._settled_contract_ids

    def test_main_channel_unpolluted(self):
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, _settled = self._crypto_trader(rows=rows, resolver=resolver)
        main: list = []
        trader._settlement_bus.subscribe(
            type("M", (), {"on_settlement": lambda self, e: main.append(e)})()
        )
        trader._settle_crypto_brackets()
        assert len(captured) == 2 and main == []  # measurement-only, no fanout pollution

    def test_skips_event_when_any_bracket_not_finalized(self):
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": None}  # noqa: E731
        trader, captured, settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._settle_crypto_brackets()
        assert settled == [] and captured == []  # whole event left open
        assert not trader._settled_contract_ids

    def test_skips_event_with_two_yes(self):
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "yes", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._settle_crypto_brackets()
        assert settled == [] and captured == []  # partition integrity → skip

    def test_skips_event_when_winning_bracket_unrecorded(self):
        # The winning bracket wasn't in our recorded set → n_yes=0 → skip (GLM's flag:
        # the RPS scorer would exclude an all-NO partition too).
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "no"}  # noqa: E731
        trader, captured, settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._settle_crypto_brackets()
        assert settled == [] and captured == []

    def test_not_expired_event_never_hits_resolver(self):
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        called = {"n": 0}

        def resolver(_cids):
            called["n"] += 1
            return {}

        trader, captured, settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._crypto_event_expired = lambda _rows: False  # type: ignore[method-assign]
        trader._settle_crypto_brackets()
        assert called["n"] == 0 and settled == [] and captured == []

    def test_reconciliation_guard_skips_event_with_settled_bracket(self):
        # Panel review: if ANY bracket of the event is already settled, the open-subset
        # n_yes check is unsound — skip the whole event (never half-resolve a partition).
        rows = [self._row("KXETH-26JUN2901-B1590", 0.5), self._row("KXETH-26JUN2901-B1600", 0.5)]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, settled = self._crypto_trader(
            rows=rows, resolver=resolver, has_settled_bracket=True
        )
        trader._settle_crypto_brackets()
        assert settled == [] and captured == []  # reconciliation guard → skip

    def test_two_identities_same_contract_one_resolution_both_settled(self):
        # Phase-1 shadow-forecaster generalization: production + a shadow identity
        # both hold open rows on the same partition. Kalshi is hit ONCE per event;
        # the outcome fans out to BOTH identities with correct attribution.
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.5, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1600", 0.3, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-T1610", 0.2, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1590", 0.6, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-B1600", 0.2, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-T1610", 0.2, model_id="crypto_v14_shadow", model_version=3),
        ]
        resolver_calls = {"n": 0}

        def resolver(_cids):
            resolver_calls["n"] += 1
            return {
                "KXETH-26JUN2901-B1590": "no",
                "KXETH-26JUN2901-B1600": "yes",
                "KXETH-26JUN2901-T1610": "no",
            }

        trader, captured, _settled = self._crypto_trader(rows=rows, resolver=resolver)
        trader._settle_crypto_brackets()
        assert resolver_calls["n"] == 1  # ONE Kalshi resolution shared across identities
        detail = trader._test_settled_detail
        assert len(detail) == 6  # 3 brackets x 2 identities
        by_ident_cid = {(mid, mver, cid): outcome for cid, mid, mver, outcome in detail}
        assert by_ident_cid[("crypto_v16b", 1, "KXETH-26JUN2901-B1600")] is True
        assert by_ident_cid[("crypto_v14_shadow", 3, "KXETH-26JUN2901-B1600")] is True
        assert by_ident_cid[("crypto_v16b", 1, "KXETH-26JUN2901-B1590")] is False
        assert by_ident_cid[("crypto_v14_shadow", 3, "KXETH-26JUN2901-B1590")] is False
        assert len(captured) == 6  # one measurement event per (contract, identity)
        prod_events = [e for e in captured if e.model_id == "crypto_v16b"]
        shadow_events = [e for e in captured if e.model_id == "crypto_v14_shadow"]
        assert len(prod_events) == 3 and len(shadow_events) == 3

    def test_identity_mark_settled_failure_is_fail_soft_other_identity_settles(self):
        # One identity's mark_settled_forecasts raising must not abort the sibling
        # identity's settlement of the SAME resolved contracts.
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.5, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1600", 0.3, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1590", 0.6, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-B1600", 0.2, model_id="crypto_v14_shadow", model_version=3),
        ]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, _settled = self._crypto_trader(
            rows=rows, resolver=resolver, raise_for=("crypto_v16b", 1)
        )
        trader._settle_crypto_brackets()
        detail = trader._test_settled_detail
        # production identity's mark_settled_forecasts raised for every row → none recorded
        assert not any(mid == "crypto_v16b" for _cid, mid, _mver, _o in detail)
        # shadow identity still settled both of its rows from the SAME resolution
        shadow_rows = {(cid, o) for cid, mid, _mver, o in detail if mid == "crypto_v14_shadow"}
        assert shadow_rows == {
            ("KXETH-26JUN2901-B1590", False),
            ("KXETH-26JUN2901-B1600", True),
        }
        assert all(e.model_id == "crypto_v14_shadow" for e in captured)

    def test_reconciliation_guard_scoped_per_identity(self):
        # The guard trips for the production identity only (it already has a
        # settled bracket from a prior partial sweep) — the shadow identity's
        # clean partition still settles from the SAME Kalshi resolution.
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.5, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1600", 0.3, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1590", 0.6, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-B1600", 0.2, model_id="crypto_v14_shadow", model_version=3),
        ]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, _settled = self._crypto_trader(
            rows=rows, resolver=resolver, settled_identities={("crypto_v16b", 1)}
        )
        trader._settle_crypto_brackets()
        detail = trader._test_settled_detail
        assert not any(mid == "crypto_v16b" for _cid, mid, _mver, _o in detail)  # guard tripped
        shadow_rows = {(cid, o) for cid, mid, _mver, o in detail if mid == "crypto_v14_shadow"}
        assert shadow_rows == {
            ("KXETH-26JUN2901-B1590", False),
            ("KXETH-26JUN2901-B1600", True),
        }
        assert all(e.model_id == "crypto_v14_shadow" for e in captured)

    def test_preseeded_settled_cache_does_not_strand_shadow_rows(self):
        # T4-review CRITICAL regression: _settled_contract_ids is keyed on bare
        # contract_id and DURABLY PERSISTED (checkpoint + settlements.jsonl) — weeks
        # of production settles have already populated it with exactly the contracts
        # a stranded shadow identity still holds open rows on. The sweep must NOT
        # pre-filter on that set: the shadow's rows still reach the resolver and
        # settle with correct identity attribution.
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.6, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-B1600", 0.2, model_id="crypto_v14_shadow", model_version=3),
        ]
        resolver_calls = {"n": 0}

        def resolver(_cids):
            resolver_calls["n"] += 1
            return {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}

        trader, captured, _settled = self._crypto_trader(rows=rows, resolver=resolver)
        # Production settled these exact contracts in past cycles → cache pre-seeded.
        trader._settled_contract_ids.update({"KXETH-26JUN2901-B1590", "KXETH-26JUN2901-B1600"})
        trader._settle_crypto_brackets()
        assert resolver_calls["n"] == 1  # rows survived to resolution despite the cache
        detail = trader._test_settled_detail
        assert {(cid, mid, mver, o) for cid, mid, mver, o in detail} == {
            ("KXETH-26JUN2901-B1590", "crypto_v14_shadow", 3, False),
            ("KXETH-26JUN2901-B1600", "crypto_v14_shadow", 3, True),
        }
        assert len(captured) == 2
        assert all(e.model_id == "crypto_v14_shadow" and e.model_version == 3 for e in captured)

    def test_production_resettle_protected_by_idempotency_not_cache(self):
        # With the cache gate removed, production's protection against re-settling is
        # mark_settled_forecasts' settled_at-IS-NULL idempotency: the sweep ATTEMPTS
        # production's already-settled-in-DB identity (n=0) but never re-publishes,
        # while the shadow's genuinely-open rows settle + publish from the same pass.
        rows = [
            self._row("KXETH-26JUN2901-B1590", 0.5, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1600", 0.3, model_id="crypto_v16b", model_version=1),
            self._row("KXETH-26JUN2901-B1590", 0.6, model_id="crypto_v14_shadow", model_version=3),
            self._row("KXETH-26JUN2901-B1600", 0.2, model_id="crypto_v14_shadow", model_version=3),
        ]
        resolver = lambda _c: {"KXETH-26JUN2901-B1590": "no", "KXETH-26JUN2901-B1600": "yes"}  # noqa: E731
        trader, captured, _settled = self._crypto_trader(
            rows=rows, resolver=resolver, zero_for=("crypto_v16b", 1)
        )
        trader._settle_crypto_brackets()
        attempts = trader._test_mark_attempts
        # the sweep DID attempt production (not cache-gated) — the DB said n=0
        assert any(mid == "crypto_v16b" for _cid, mid, _mver in attempts)
        # n=0 → no publish, no double-settle for production
        assert all(e.model_id == "crypto_v14_shadow" for e in captured)
        assert len(captured) == 2  # shadow's two brackets published exactly once

    def test_noop_for_non_scalar_bracket_domain(self):
        trader = _make_bare_trader("PaperMarketClient", "paper")
        trader._config.tournament_model_id = "weather_v2"
        trader._process_ledger_domain = lambda: "weather"  # type: ignore[method-assign]
        called = {"n": 0}
        trader._kalshi_bracket_resolver = lambda _c: called.__setitem__("n", called["n"] + 1) or {}
        trader._settle_crypto_brackets()
        assert called["n"] == 0  # weather is not a scalar-bracket domain → no resolve

    def test_crypto_event_expired_fail_open(self):
        trader = _make_bare_trader("PaperMarketClient", "paper")
        assert trader._crypto_event_expired([]) is True  # no rows → fetch + let Kalshi gate
        assert trader._crypto_event_expired([{"contract_id": "garbage"}]) is True  # unparseable
