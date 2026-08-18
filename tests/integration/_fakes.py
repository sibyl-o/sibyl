"""In-process fakes for integration tests.

These avoid the live broker/network surface while keeping the rest of
the pipeline exercising real DB + real domain logic. Pattern follows
the planner/CLI split: the pure planner is tested at the unit layer,
while integration tests stub only what crosses the network.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.markets.base import (
    Fill,
    MarketData,
    Order,
    OrderStatus,
    Position,
    Side,
)


class FakePublicClient:
    """In-memory stand-in for ``sibyl.exchanges.public.client.PublicClient``.

    Async surface mirrors the real client's methods used by the Festina
    executor (`get_positions`, `get_batch_quotes`, `place_order`,
    `close`). Other methods raise ``AttributeError`` so a misuse fails
    loudly rather than returning silent garbage.

    Construct with seed data:

        client = FakePublicClient(
            positions={"AAPL": 50},
            quotes_cents={"AAPL": 20000, "SPY": 40000},
        )

    Track placed orders via ``placed_orders``.
    """

    def __init__(
        self,
        *,
        positions: dict[str, int] | None = None,
        quotes_cents: dict[str, int] | None = None,
        balance_cents: int = 100_000_00,  # $100k default — matches CLI default
        place_order_should_raise: Exception | None = None,
    ) -> None:
        self._positions: dict[str, int] = dict(positions or {})
        self._quotes: dict[str, int] = dict(quotes_cents or {})
        self._balance_cents = balance_cents
        self._place_order_should_raise = place_order_should_raise
        self.placed_orders: list[Order] = []
        self.close_call_count = 0

    async def get_positions(self) -> list[Position]:
        """Positions as the REAL clients return them: magnitude + side.

        Audit finding R1 (2026-08-17). This previously hardcoded
        ``side=Side.BUY`` and filtered ``if qty > 0``, which made a SHORT
        structurally unrepresentable — so no test could construct the input
        that broke `festina_cli`'s position map, and the bug lived until an
        audit read the converters.

        Both real converters put the sign in ``.side`` and take ``abs()`` of the
        quantity (``public/schemas.py``, ``alpaca/client.py``), and Public's
        docstring states outright that whole-share shorts come back as
        ``Side.SELL``. The fake now does the same, so a negative seeded
        quantity produces a real short.
        """
        return [
            Position(
                contract_id=ticker,
                side=Side.BUY if qty > 0 else Side.SELL,
                quantity=abs(qty),
                avg_entry_cents=self._quotes.get(ticker, 10000),
            )
            for ticker, qty in self._positions.items()
            if abs(qty) > 0
        ]

    async def get_batch_quotes(self, symbols: list[str]) -> dict[str, MarketData]:
        out: dict[str, MarketData] = {}
        for s in symbols:
            price = self._quotes.get(s, 0)
            if price <= 0:
                continue
            out[s] = MarketData(
                contract_id=s,
                last_price_cents=price,
                yes_bid_cents=price - 5,
                yes_ask_cents=price + 5,
                volume_24h=0,
                open_interest=0,
            )
        return out

    async def place_order(self, order: Order) -> Order:
        if self._place_order_should_raise is not None:
            raise self._place_order_should_raise
        # Echo the order with a fake exchange ID so the executor's
        # ledger.record() captures something non-empty.
        order.exchange_order_id = f"FAKE-{len(self.placed_orders) + 1:04d}"
        order.status = OrderStatus.PENDING
        order.updated_at = datetime.now(UTC)
        self.placed_orders.append(order)
        # Mirror real-world behavior: BUY adds to positions, SELL reduces.
        sign = 1 if order.side == Side.BUY else -1
        self._positions[order.contract_id] = (
            self._positions.get(order.contract_id, 0) + sign * order.quantity
        )
        return order

    async def close(self) -> None:
        self.close_call_count += 1

    async def get_balance_cents(self) -> int:
        # Used by FestinaRiskGate for cash-floor check. Returns the
        # configured seed balance; in real life buying_power changes
        # with positions, but the gate snapshot semantics mean the
        # caller queries this once before the order loop runs.
        return self._balance_cents

    # Methods the executor doesn't call but that exist on the real client.
    # Raise to fail loudly if a future change starts depending on them.
    async def cancel_order(self, order_id: str) -> Order:
        raise AttributeError("FakePublicClient.cancel_order not implemented")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        raise AttributeError("FakePublicClient.get_fills not implemented")

    # Sentinel marker so test code can `isinstance` if it needs to.
    @property
    def is_fake(self) -> bool:
        return True
