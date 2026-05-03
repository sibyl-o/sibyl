"""Tests for the WalkForwardLiveBacktester futures-pipeline wiring.

Verifies:

1. ``enable_futures_pipeline=False`` (default) → drivers stay None and the
   backtester behaves identically to the pre-futures version.
2. ``enable_futures_pipeline=True`` constructs all three drivers.
3. _step_futures_pipeline updates result counters per driver call.
4. Margin call event sets futures_pipeline_aborted when configured.
"""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.backtesting.walk_forward_live import (
    LiveBacktestConfig,
    LiveBacktestResult,
    WalkForwardLiveBacktester,
)
from sibyl.markets.base import Position, Side


# ---------------------------------------------------------------------------
# Driver wiring presence
# ---------------------------------------------------------------------------


def test_default_config_does_not_construct_drivers() -> None:
    """Default enable_futures_pipeline=False → all three driver fields are None."""
    cfg = LiveBacktestConfig()
    bt = WalkForwardLiveBacktester(cfg)
    bt._build_futures_drivers(bus=None)  # type: ignore[arg-type]
    assert bt._futures_mtm_driver is None
    assert bt._futures_margin_enforcer is None
    assert bt._futures_roll_driver is None


def test_enabled_config_constructs_all_three_drivers() -> None:
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = LiveBacktestConfig(enable_futures_pipeline=True)
    bt = WalkForwardLiveBacktester(cfg)
    bus = SettlementBus()
    bt._build_futures_drivers(bus)
    assert bt._futures_mtm_driver is not None
    assert bt._futures_margin_enforcer is not None
    assert bt._futures_roll_driver is not None


# ---------------------------------------------------------------------------
# Per-day step
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_step_futures_pipeline_returns_false_when_drivers_disabled() -> None:
    cfg = LiveBacktestConfig()
    bt = WalkForwardLiveBacktester(cfg)
    result = LiveBacktestResult(initial_capital_cents=10_000_000)
    abort = await bt._step_futures_pipeline(date(2026, 5, 2), [], 10_000_000, result)
    assert abort is False
    # Counters stay at 0
    assert result.mtm_events_emitted == 0
    assert result.margin_call_events == 0


@pytest.mark.asyncio
async def test_step_futures_pipeline_emits_mtm_events_for_held_positions() -> None:
    """With a settlement-price fixture and a held futures position, the
    MTM driver emits an event and result.mtm_events_emitted increments."""
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = LiveBacktestConfig(
        enable_futures_pipeline=True,
        futures_settlement_prices={
            ("ESM26", "2026-05-02"): 528_000,
        },
    )
    bt = WalkForwardLiveBacktester(cfg)
    bt._build_futures_drivers(SettlementBus())

    held = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    result = LiveBacktestResult(initial_capital_cents=10_000_000)
    abort = await bt._step_futures_pipeline(
        date(2026, 5, 2),
        [held],
        equity_cents=10_000_000,
        result=result,
    )

    assert abort is False
    assert result.mtm_events_emitted == 1


@pytest.mark.asyncio
async def test_step_futures_pipeline_emits_roll_signal_inside_window() -> None:
    """ESM26 expires 2026-06-19; 8-day window → roll signal on 2026-06-11."""
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = LiveBacktestConfig(enable_futures_pipeline=True)
    bt = WalkForwardLiveBacktester(cfg)
    bt._build_futures_drivers(SettlementBus())

    held = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    result = LiveBacktestResult(initial_capital_cents=10_000_000)
    abort = await bt._step_futures_pipeline(
        date(2026, 6, 11),
        [held],
        equity_cents=10_000_000,
        result=result,
    )
    assert abort is False
    assert result.roll_signals_emitted == 1


@pytest.mark.asyncio
async def test_step_futures_pipeline_aborts_on_margin_call() -> None:
    """Equity too small for a held ES position → margin call → abort=True."""
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = LiveBacktestConfig(
        enable_futures_pipeline=True,
        futures_abort_on_margin_call=True,
    )
    bt = WalkForwardLiveBacktester(cfg)
    bt._build_futures_drivers(SettlementBus())

    held = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    result = LiveBacktestResult(initial_capital_cents=1_000_000)
    abort = await bt._step_futures_pipeline(
        date(2026, 5, 2),
        [held],
        equity_cents=1_000_000,  # 1 ES margin > 100% util
        result=result,
    )
    assert abort is True
    assert result.margin_call_events == 1
    assert result.futures_pipeline_aborted is True


@pytest.mark.asyncio
async def test_step_futures_pipeline_continues_on_margin_call_when_configured() -> None:
    """abort=False keeps the run going even after a margin event fires."""
    from sibyl.learning.settlement_bus import SettlementBus

    cfg = LiveBacktestConfig(
        enable_futures_pipeline=True,
        futures_abort_on_margin_call=False,
    )
    bt = WalkForwardLiveBacktester(cfg)
    bt._build_futures_drivers(SettlementBus())

    held = Position(
        contract_id="ESM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    result = LiveBacktestResult(initial_capital_cents=1_000_000)
    abort = await bt._step_futures_pipeline(
        date(2026, 5, 2),
        [held],
        equity_cents=1_000_000,
        result=result,
    )
    assert abort is False  # honored even though event fired
    assert result.margin_call_events == 1
    assert result.futures_pipeline_aborted is False


# ---------------------------------------------------------------------------
# Result counters
# ---------------------------------------------------------------------------


def test_result_summary_includes_futures_counters() -> None:
    """The summary dict surfaces the four new counters."""
    result = LiveBacktestResult(
        initial_capital_cents=10_000_000,
        mtm_events_emitted=5,
        roll_signals_emitted=2,
        margin_call_events=1,
        futures_pipeline_aborted=True,
    )
    summary = result.summary()
    assert summary["mtm_events_emitted"] == 5
    assert summary["roll_signals_emitted"] == 2
    assert summary["margin_call_events"] == 1
    assert summary["futures_pipeline_aborted"] is True
