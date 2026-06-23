"""Task 5: Thread Order.fee_cents into PnLTracker + shadow ledger fill.

Tests that _shadow_ledger_fill passes fee_cents from the Order onto the
LedgerEvent written to the append-only shadow log.
"""

import sibyl.execution.live_trader as lt
from sibyl.markets.base import Order, OrderType, Side


class _CapturingTracker:
    def __init__(self):
        self.calls = []

    def record_fill(self, contract_id, side, price_cents, quantity, fee_cents=0):
        self.calls.append({"fee_cents": fee_cents, "price": price_cents, "qty": quantity})


def test_shadow_ledger_fill_carries_order_fee(monkeypatch):
    captured = {}

    def _fake_append(event, *, db=None):
        captured["event"] = event
        return True

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    monkeypatch.setattr("sibyl.learning.paper_ledger.append_event", _fake_append)

    trader = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
    trader._process_ledger_domain = lambda: "crypto"
    trader._resolve_ledger_domain = lambda cid: "crypto"
    trader._ledger_account = lambda: "paper"
    order = Order(
        order_id="o1",
        contract_id="KXBTC-26JUN2111-B63950",
        side=Side.YES,
        quantity=100,
        price_cents=50,
        order_type=OrderType.LIMIT,
    )
    order.filled_quantity = 100
    order.fee_cents = 200
    trader._shadow_ledger_fill(order, 50)
    assert captured["event"].fee_cents == 200
