"""
Tests for fee model injection into PaperMarketClient.

Verifies that when a CostModel is supplied the paper client:
 - charges the variable fee (not the flat fallback) on each fill
 - accumulates it into Order.fee_cents
"""

import asyncio

from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.markets.base import Order, OrderType, Side
from sibyl.markets.paper_client import PaperMarketClient


def _run(coro):
    return asyncio.run(coro)


def test_paper_fill_charges_variable_kalshi_fee():
    """Variable fee (KalshiCostModel) is applied to paper fills.

    KALSHI_COSTS.fee_cents is ceil(0.07 * C * P * (1-P)) on the ORDER aggregate
    (ADR-027: rounded UP, charged once on the order), not a per-contract round().
    """
    client = PaperMarketClient(
        initial_balance_cents=1_000_000,
        default_spread_cents=2,
        fee_model=KALSHI_COSTS,
        ioc_mode=True,
    )
    # Register the contract so the client can look up a market for it
    client.register_contract(
        "KXBTC-26JUN2111-B63950",
        mid_price_cents=50,
    )
    # price_cents=52 >= ask(mid=50, half_spread=1 → ask=51) → immediate fill at 51
    order = Order(
        order_id="o1",
        contract_id="KXBTC-26JUN2111-B63950",
        side=Side.YES,
        quantity=100,
        price_cents=52,
        order_type=OrderType.LIMIT,
    )
    placed = _run(client.place_order(order))
    assert placed.status.value == "filled", f"expected filled, got {placed.status}"

    # Collect fills for this order
    fills = [f for f in client._fills if f.order_id == "o1"]
    assert fills, "expected an immediate fill in IOC mode"

    # fill_price=51 (ask): KALSHI_COSTS.fee_cents(51, 100)
    #   ceil(7 * 100 * 51 * 49 / 10_000) = ceil(174.93) = 175c on the aggregate.
    #   (Was 200c: round(1.7493) = 2c/contract x 100 — which also charged 0c on
    #   any fill at <= 7c or >= 93c.)
    total_fee = sum(f.fee_cents for f in fills)
    assert total_fee == 175, f"expected 175c total fee, got {total_fee}"

    stored = _run(client.get_order(order.order_id))
    assert stored.fee_cents == 175, f"expected order.fee_cents==175, got {stored.fee_cents}"


def test_paper_fill_flat_fee_fallback():
    """Without a fee_model, the flat fee_per_contract_cents is used."""
    client = PaperMarketClient(
        initial_balance_cents=1_000_000,
        default_spread_cents=2,
        fee_per_contract_cents=3,  # 3c flat per contract
        ioc_mode=True,
    )
    client.register_contract("KC-WIN", mid_price_cents=50)
    # price_cents=52 >= ask(mid=50, half_spread=1 → ask=51) → immediate fill at 51
    order = Order(
        order_id="o2",
        contract_id="KC-WIN",
        side=Side.YES,
        quantity=10,
        price_cents=52,
        order_type=OrderType.LIMIT,
    )
    placed = _run(client.place_order(order))
    assert placed.status.value == "filled"

    fills = [f for f in client._fills if f.order_id == "o2"]
    total_fee = sum(f.fee_cents for f in fills)
    assert total_fee == 30, f"expected 30c (3c * 10), got {total_fee}"

    stored = _run(client.get_order("o2"))
    assert stored.fee_cents == 30
