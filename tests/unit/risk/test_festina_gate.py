"""Unit tests for FestinaRiskGate."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.festina_gate import (
    AccountState,
    FestinaRiskGate,
    FestinaRiskGateConfig,
    GateDecision,
)
from sibyl.trading.festina.executor import OrderIntent, OrderPlan


def _plan(orders: list[OrderIntent], total_buy: float = 0.0, total_sell: float = 0.0) -> OrderPlan:
    # Tests pass `total_buy` / `total_sell` in dollars for readability;
    # OrderPlan now prefers cents so we convert at the boundary. The
    # __post_init__ shadow-mirror would also handle this, but explicit
    # cents construction documents the project convention.
    return OrderPlan(
        orders=orders,
        total_buy_cents=int(round(total_buy * 100)),
        total_sell_cents=int(round(total_sell * 100)),
    )


def _intent(ticker: str = "AAPL", side: str = "BUY", qty: int = 50) -> OrderIntent:
    notional_cents = qty * 20000 if side == "BUY" else -qty * 20000  # 20000c = $200
    return OrderIntent(
        ticker=ticker,
        side=side,  # type: ignore[arg-type]
        quantity=qty,
        limit_price_cents=20000,
        reason="NEW_POSITION",
        target_weight=0.10,
        current_weight=0.0,
        notional_cents=notional_cents,
    )


class TestConfigValidation:
    def test_max_orders_zero_or_negative_rejected(self):
        with pytest.raises(ValueError, match="max_orders_per_run"):
            FestinaRiskGateConfig(max_orders_per_run=0)
        with pytest.raises(ValueError, match="max_orders_per_run"):
            FestinaRiskGateConfig(max_orders_per_run=-5)

    def test_halt_threshold_out_of_range_rejected(self):
        with pytest.raises(ValueError, match="halt_threshold_pct"):
            FestinaRiskGateConfig(halt_threshold_pct=0.0)
        with pytest.raises(ValueError, match="halt_threshold_pct"):
            FestinaRiskGateConfig(halt_threshold_pct=1.5)

    def test_negative_slippage_buffer_rejected(self):
        with pytest.raises(ValueError, match="slippage_buffer"):
            FestinaRiskGateConfig(slippage_buffer=-0.01)


class TestMaxOrdersLayer:
    def test_under_cap_passes(self):
        plan = _plan([_intent() for _ in range(40)], total_buy=1000.0)
        gate = FestinaRiskGate(FestinaRiskGateConfig(max_orders_per_run=50))
        decision = gate.check(plan, AccountState(buying_power_cents=100_000_000))
        assert decision.allowed
        assert decision.reasons == []

    def test_over_cap_blocks_with_actionable_message(self):
        plan = _plan([_intent() for _ in range(60)], total_buy=1000.0)
        gate = FestinaRiskGate(FestinaRiskGateConfig(max_orders_per_run=50))
        decision = gate.check(plan, AccountState(buying_power_cents=100_000_000))
        assert decision.blocked
        assert any("max_orders_per_run" in r for r in decision.reasons)
        assert any("--max-orders" in r for r in decision.reasons)

    def test_at_cap_passes(self):
        # Boundary: exactly at cap should be allowed.
        plan = _plan([_intent() for _ in range(50)], total_buy=1000.0)
        gate = FestinaRiskGate(FestinaRiskGateConfig(max_orders_per_run=50))
        decision = gate.check(plan, AccountState(buying_power_cents=100_000_000))
        assert decision.allowed


class TestDrawdownLayer:
    def test_passes_when_below_halt_threshold(self):
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig(halt_threshold_pct=0.15))
        decision = gate.check(
            plan,
            AccountState(buying_power_cents=10_000_000, current_drawdown_pct=0.10),
        )
        assert decision.allowed

    def test_blocks_when_at_or_above_halt_threshold(self):
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig(halt_threshold_pct=0.15))
        decision = gate.check(
            plan,
            AccountState(buying_power_cents=10_000_000, current_drawdown_pct=0.20),
        )
        assert decision.blocked
        assert any("drawdown_halt" in r for r in decision.reasons)

    def test_uses_monitor_when_injected(self):
        # Inject a monitor with an actual drawdown — gate should prefer
        # the monitor's reading over what's in AccountState.
        monitor = DrawdownMonitor(initial_equity_cents=100_000_00)
        # Drop to $80k (20% drawdown).
        monitor.record_equity(80_000_00, datetime(2026, 4, 18, tzinfo=UTC))
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(
            FestinaRiskGateConfig(halt_threshold_pct=0.15),
            drawdown_monitor=monitor,
        )
        # AccountState says 0% but the monitor knows 20%; gate halts.
        decision = gate.check(
            plan,
            AccountState(buying_power_cents=10_000_000, current_drawdown_pct=0.0),
        )
        assert decision.blocked

    def test_monitor_at_peak_does_not_halt(self):
        # Initial-snapshot-only monitor — current equity == peak, drawdown 0.
        # Even with a tight threshold, should_halt returns False.
        monitor = DrawdownMonitor(initial_equity_cents=100_000_00)
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(
            FestinaRiskGateConfig(halt_threshold_pct=0.05),  # tight threshold
            drawdown_monitor=monitor,
        )
        decision = gate.check(plan, AccountState(buying_power_cents=10_000_000))
        assert decision.allowed


class TestCashFloorLayer:
    def test_passes_when_buying_power_covers_buys_with_slippage(self):
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig(slippage_buffer=0.02))
        # Need 10_000 * 1.02 = 10_200; we have 12_000 → pass.
        decision = gate.check(plan, AccountState(buying_power_cents=1_200_000))
        assert decision.allowed

    def test_blocks_when_buying_power_below_required(self):
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig(slippage_buffer=0.02))
        # Need 10_200; we have 10_000 → block.
        decision = gate.check(plan, AccountState(buying_power_cents=1_000_000))
        assert decision.blocked
        assert any("cash_floor" in r for r in decision.reasons)

    def test_no_buys_skips_cash_check_entirely(self):
        # Pure-sell plan (e.g. EXIT all positions) — cash check is N/A.
        plan = _plan([_intent(side="SELL")], total_sell=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig())
        decision = gate.check(plan, AccountState(buying_power_cents=0))
        assert decision.allowed


class TestLayeredAggregation:
    def test_all_three_layers_can_block_simultaneously(self):
        plan = _plan([_intent() for _ in range(60)], total_buy=10_000)
        gate = FestinaRiskGate(
            FestinaRiskGateConfig(
                max_orders_per_run=50,
                halt_threshold_pct=0.15,
                slippage_buffer=0.02,
            )
        )
        decision = gate.check(
            plan,
            AccountState(buying_power_cents=500_000, current_drawdown_pct=0.20),
        )
        assert decision.blocked
        # All three reasons present — operator sees the full picture.
        assert len(decision.reasons) == 3

    def test_clean_pass_returns_empty_reasons(self):
        plan = _plan([_intent()], total_buy=10_000)
        gate = FestinaRiskGate(FestinaRiskGateConfig())
        decision = gate.check(plan, AccountState(buying_power_cents=10_000_000))
        assert decision.allowed
        assert decision.reasons == []


class TestGateDecision:
    def test_blocked_property_inverts_allowed(self):
        d_pass = GateDecision(allowed=True, reasons=[])
        d_block = GateDecision(allowed=False, reasons=["test"])
        assert not d_pass.blocked
        assert d_block.blocked
