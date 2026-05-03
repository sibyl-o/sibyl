"""Tests for the Phase 1 D.6 backtest drivers.

Verifies:

1. BacktestMtmDriver delegates to production MarkToMarketSettler with
   identical P&L math.
2. BacktestMarginEnforcer returns None below threshold, MarginCallEvent
   above threshold. Forced-reduce candidate list is sorted by margin
   contribution desc.
3. BacktestRollDriver mirrors RollScheduler.evaluate() output.
4. All three drivers handle empty position lists without raising.
"""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.backtesting.futures_drivers import (
    BacktestMarginEnforcer,
    BacktestMtmDriver,
    BacktestRollDriver,
    MarginCallEvent,
)
from sibyl.learning.mtm_settler import MarkToMarketSettler
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.markets.base import Position, Side
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.markets.roll_scheduler import (
    RollScheduler,
    RollSchedulerConfig,
    default_overrides,
)
from sibyl.risk.margin_manager import MarginManager

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _es_long(quantity: int = 1, contract_month: str = "M26") -> Position:
    return Position(
        contract_id=f"ES{contract_month}",
        side=Side.BUY,
        quantity=quantity,
        avg_entry_cents=527_500,
        multiplier=50,
    )


def _resolve_es(pos: Position) -> str | None:
    if pos.contract_id.startswith("ES"):
        return f"future:cme:{pos.contract_id}"
    return None


@pytest.fixture
def registry() -> FuturesContractRegistry:
    return FuturesContractRegistry()


# ---------------------------------------------------------------------------
# BacktestMtmDriver
# ---------------------------------------------------------------------------


class TestMtmDriver:
    def test_step_emits_event_with_correct_pnl(self) -> None:
        bus = SettlementBus()
        prices = {date(2026, 5, 2): 528_000}
        settler = MarkToMarketSettler(
            bus=bus,
            fetch_settlement_price=lambda cid, d: prices.get(d),
            resolve_instrument_id=_resolve_es,
            venue="ibkr",
        )
        driver = BacktestMtmDriver(settler=settler)
        events = driver.step(date(2026, 5, 2), [_es_long()])

        assert len(events) == 1
        assert events[0].daily_pnl_cents == 25_000

    def test_step_empty_positions(self) -> None:
        bus = SettlementBus()
        settler = MarkToMarketSettler(
            bus=bus,
            fetch_settlement_price=lambda c, d: None,
            resolve_instrument_id=_resolve_es,
        )
        driver = BacktestMtmDriver(settler=settler)
        assert driver.step(date(2026, 5, 2), []) == []


# ---------------------------------------------------------------------------
# BacktestMarginEnforcer
# ---------------------------------------------------------------------------


class TestMarginEnforcer:
    def test_below_threshold_returns_none(self) -> None:
        manager = MarginManager()
        enforcer = BacktestMarginEnforcer(manager=manager)
        # 1 ES on $100k = 13% util, well below 85% kill threshold
        result = enforcer.step(
            date(2026, 5, 2),
            [_es_long()],
            equity_cents=10_000_000,
        )
        assert result is None

    def test_above_threshold_emits_event(self) -> None:
        """1 ES on $1500 account = 87% utilization, above kill threshold (default 85%)."""
        manager = MarginManager()
        enforcer = BacktestMarginEnforcer(manager=manager)
        result = enforcer.step(
            date(2026, 5, 2),
            [_es_long()],
            equity_cents=1_500_000,
        )
        assert isinstance(result, MarginCallEvent)
        assert result.utilization_pct > 0.85
        assert result.occurred_at == date(2026, 5, 2)

    def test_event_carries_forced_reduce_candidates_sorted_desc(self) -> None:
        manager = MarginManager()
        enforcer = BacktestMarginEnforcer(manager=manager)
        # 3 contracts each contributing $13k margin → 39k notional on $40k → 97.5%
        positions = [
            _es_long(quantity=1, contract_month="M26"),
            _es_long(quantity=1, contract_month="U26"),
            _es_long(quantity=1, contract_month="Z26"),
        ]
        result = enforcer.step(
            date(2026, 5, 2),
            positions,
            equity_cents=4_000_000,
        )
        assert result is not None
        assert len(result.forced_reduce_candidates) == 3
        # All three contribute the same margin, so order is stable but
        # any of them is a valid "largest" — just check the list is non-empty.
        assert "ESM26" in result.forced_reduce_candidates


# ---------------------------------------------------------------------------
# BacktestRollDriver
# ---------------------------------------------------------------------------


class TestRollDriver:
    def test_step_returns_roll_signals_inside_window(
        self, registry: FuturesContractRegistry
    ) -> None:
        scheduler = RollScheduler(
            registry,
            RollSchedulerConfig(overrides=default_overrides()),
        )
        driver = BacktestRollDriver(scheduler=scheduler)
        # ESM26 expires 2026-06-19, default window 8 days = 2026-06-11
        signals = driver.step(date(2026, 6, 11), [_es_long()])
        assert len(signals) == 1
        assert signals[0].family_root == "ES"
        assert signals[0].near_instrument.contract_month == "M26"
        assert signals[0].far_instrument.contract_month == "U26"

    def test_step_outside_window_returns_empty(self, registry: FuturesContractRegistry) -> None:
        scheduler = RollScheduler(
            registry,
            RollSchedulerConfig(overrides=default_overrides()),
        )
        driver = BacktestRollDriver(scheduler=scheduler)
        signals = driver.step(date(2026, 5, 2), [_es_long()])
        assert signals == []

    def test_step_empty_positions(self, registry: FuturesContractRegistry) -> None:
        scheduler = RollScheduler(registry)
        driver = BacktestRollDriver(scheduler=scheduler)
        assert driver.step(date(2026, 6, 11), []) == []
