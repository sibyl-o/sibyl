"""Tests for order tracker persistence (Step 5).

Verifies snapshot/restore round-trip and checkpoint integration.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor, TrackedOrder
from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.trading.signal import Signal


def _signal(contract_id: str = "TEST-01") -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=10,
        price_cents=55,
        edge_cents=5,
        model_prob=0.60,
        confidence=0.8,
        strategy="test_strat",
    )


def _make_executor() -> TradeExecutor:
    from unittest.mock import AsyncMock

    return TradeExecutor(AsyncMock(), config=ExecutorConfig())


class TestSnapshotTrackedOrders:
    """Verify snapshot only includes active orders."""

    def test_snapshot_empty(self):
        executor = _make_executor()
        assert executor.snapshot_tracked_orders() == []

    def test_snapshot_active_only(self):
        executor = _make_executor()

        # Active order
        sig1 = _signal("ACTIVE-01")
        order1 = Order(
            order_id="o1",
            contract_id="ACTIVE-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        executor._tracked["o1"] = TrackedOrder(signal=sig1, order=order1)

        # Filled order (should NOT be in snapshot)
        sig2 = _signal("FILLED-01")
        order2 = Order(
            order_id="o2",
            contract_id="FILLED-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.FILLED,
        )
        executor._tracked["o2"] = TrackedOrder(signal=sig2, order=order2)

        snapshot = executor.snapshot_tracked_orders()
        assert len(snapshot) == 1
        assert snapshot[0]["order_id"] == "o1"
        assert snapshot[0]["contract_id"] == "ACTIVE-01"
        assert snapshot[0]["side"] == "yes"
        assert snapshot[0]["strategy"] == "test_strat"

    def test_snapshot_fields(self):
        executor = _make_executor()
        sig = _signal()
        order = Order(
            order_id="o-snap",
            contract_id="TEST-01",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        executor._tracked["o-snap"] = TrackedOrder(
            signal=sig,
            order=order,
            attempts=3,
        )

        snapshot = executor.snapshot_tracked_orders()
        entry = snapshot[0]
        assert entry["attempts"] == 3
        assert entry["model_prob"] == 0.60
        assert "submitted_at" in entry


class TestRestoreTrackedOrders:
    """Verify restore rebuilds tracked orders."""

    def test_round_trip(self):
        executor = _make_executor()

        sig = _signal("ROUND-TRIP")
        order = Order(
            order_id="o-rt",
            contract_id="ROUND-TRIP",
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        executor._tracked["o-rt"] = TrackedOrder(signal=sig, order=order, attempts=2)

        snapshot = executor.snapshot_tracked_orders()

        # Restore into a fresh executor
        executor2 = _make_executor()
        restored = executor2.restore_tracked_orders(snapshot)
        assert restored == 1
        assert "o-rt" in executor2._tracked
        tracked = executor2._tracked["o-rt"]
        assert tracked.signal.contract_id == "ROUND-TRIP"
        assert tracked.order.price_cents == 55
        assert tracked.attempts == 2

    def test_restore_skips_duplicates(self):
        executor = _make_executor()

        data = [
            {
                "order_id": "dup",
                "contract_id": "T",
                "side": "yes",
                "price_cents": 50,
                "quantity": 5,
                "status": "open",
            },
        ]
        assert executor.restore_tracked_orders(data) == 1
        assert executor.restore_tracked_orders(data) == 0  # Already exists

    def test_restore_empty_list(self):
        executor = _make_executor()
        assert executor.restore_tracked_orders([]) == 0


class TestCheckpointIntegration:
    """Verify tracked orders survive checkpoint save/load round-trip."""

    def test_checkpoint_includes_tracked_orders(self, tmp_path: Path):
        tracker = PnLTracker(initial_equity_cents=10000)
        orders = [
            {
                "order_id": "cp-1",
                "contract_id": "T-1",
                "side": "yes",
                "price_cents": 60,
                "quantity": 5,
                "status": "open",
            },
        ]

        cp_path = tmp_path / "checkpoint.json"
        tracker.save_checkpoint(cp_path, tracked_orders=orders)

        # Read raw JSON
        data = json.loads(cp_path.read_text())
        assert "tracked_orders" in data
        assert len(data["tracked_orders"]) == 1

        # Load and verify auxiliary
        restored = PnLTracker.from_checkpoint(cp_path)
        aux = restored.auxiliary_state
        assert aux["tracked_orders"] is not None
        assert len(aux["tracked_orders"]) == 1
        assert aux["tracked_orders"][0]["order_id"] == "cp-1"

    def test_checkpoint_without_tracked_orders(self, tmp_path: Path):
        """Backwards compat: no tracked_orders key → None in auxiliary."""
        tracker = PnLTracker(initial_equity_cents=10000)
        cp_path = tmp_path / "checkpoint.json"
        tracker.save_checkpoint(cp_path)

        restored = PnLTracker.from_checkpoint(cp_path)
        aux = restored.auxiliary_state
        assert aux.get("tracked_orders") is None
