"""Tests for conservative paper fill mode (Item 5.3)."""

import pytest

from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.markets.paper_client import PaperMarketClient


class TestConservativeFill:
    @pytest.fixture
    def conservative_client(self):
        c = PaperMarketClient(
            initial_balance_cents=100_000,
            ioc_mode=False,
            conservative_fill=True,
            trade_through_ticks=1,
        )
        c.register_contract("TEST", mid_price_cents=50)
        return c

    @pytest.fixture
    def normal_client(self):
        c = PaperMarketClient(
            initial_balance_cents=100_000,
            ioc_mode=False,
            conservative_fill=False,
        )
        c.register_contract("TEST", mid_price_cents=50)
        return c

    @pytest.mark.asyncio
    async def test_conservative_no_fill_at_limit(self, conservative_client):
        """Conservative: order at limit price does NOT fill."""
        c = conservative_client
        order = Order(
            order_id="t1",
            contract_id="TEST",
            side=Side.YES,
            price_cents=48,
            quantity=1,
        )
        await c.place_order(order)
        # Move price so ask = 48 (exactly at limit)
        # Default spread is 4 (half_spread=2), so mid=46 → ask=48
        c.set_price("TEST", 46)
        # Should NOT fill in conservative mode
        order_result = await c.get_order("t1")
        # In conservative mode with 1-tick trade-through,
        # ask=48 at limit=48 should NOT fill
        assert order_result.status != OrderStatus.FILLED

    @pytest.mark.asyncio
    async def test_conservative_fills_on_trade_through(self, conservative_client):
        """Conservative: fills when price trades THROUGH limit."""
        c = conservative_client
        order = Order(
            order_id="t2",
            contract_id="TEST",
            side=Side.YES,
            price_cents=48,
            quantity=1,
        )
        await c.place_order(order)
        # Move price significantly below: mid=42 → ask=44, well below 48-1=47
        fills = c.set_price("TEST", 42)
        assert len(fills) > 0

    @pytest.mark.asyncio
    async def test_normal_fills_at_limit(self, normal_client):
        """Normal mode: fills at limit price."""
        c = normal_client
        order = Order(
            order_id="t3",
            contract_id="TEST",
            side=Side.YES,
            price_cents=48,
            quantity=1,
        )
        await c.place_order(order)
        c.set_price("TEST", 46)  # ask = 48 = limit
        order_result = await c.get_order("t3")
        assert order_result.status == OrderStatus.FILLED

    @pytest.mark.asyncio
    async def test_latency_parameter_accepted(self):
        """latency_ms parameter is accepted without error."""
        c = PaperMarketClient(
            initial_balance_cents=100_000,
            latency_ms=200,
        )
        assert c._latency_ms == 200
