"""WS-FLY FLY-2: production wiring for the daily MTM settler.

Resolver + async price-gather + build_mtm_settler, plus a producer→consumer
integration (settle → MarkToMarketEvent → MtmAnomalySubscriber ticket).
"""

from __future__ import annotations

import asyncio
from datetime import date

from sibyl.learning.mtm_producer import (
    build_mtm_settler,
    gather_settlement_prices,
    make_instrument_id_resolver,
)
from sibyl.learning.mtm_settler import MarkToMarketSettler
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.markets.base import Position, Side


def _pos(contract_id: str, qty: int = 1, multiplier: int = 50) -> Position:
    return Position(
        contract_id=contract_id,
        side=Side.BUY,
        quantity=qty,
        avg_entry_cents=500_000,
        multiplier=multiplier,
    )


class _MockFuturesClient:
    """Async client stub: returns a fixed settle price for any futures instrument."""

    def __init__(self, price: int | None) -> None:
        self.price = price
        self.calls: list = []

    async def get_settlement_price(self, instrument, settlement_date):  # noqa: ANN001
        self.calls.append(instrument)
        if self.price is None:
            return None
        return self.price


class _RaisingClient:
    async def get_settlement_price(self, instrument, settlement_date):  # noqa: ANN001
        raise RuntimeError("IB Gateway disconnected")


class TestResolver:
    def test_equity_index_future_resolves(self) -> None:
        resolve = make_instrument_id_resolver()
        assert resolve(_pos("ESM26")) == "future:cme:ESM26"

    def test_commodity_future_resolves_with_its_exchange(self) -> None:
        resolve = make_instrument_id_resolver()
        # CL trades on NYMEX — the instrument_id carries the family's exchange.
        assert resolve(_pos("CLN26")) == "future:nymex:CLN26"

    def test_non_futures_returns_none(self) -> None:
        resolve = make_instrument_id_resolver()
        assert resolve(_pos("AAPL")) is None
        assert resolve(_pos("KXNFLGAME-26-BUF")) is None


class TestGatherPrices:
    def test_fetches_futures_skips_non_futures(self) -> None:
        client = _MockFuturesClient(price=500_000)
        positions = [_pos("ESM26"), _pos("AAPL")]
        out = asyncio.run(gather_settlement_prices(client, positions, date(2026, 6, 5)))
        assert out == {"ESM26": 500_000}
        assert len(client.calls) == 1  # only the futures contract was fetched

    def test_unpublished_settle_is_omitted(self) -> None:
        client = _MockFuturesClient(price=None)  # settle not yet published
        out = asyncio.run(gather_settlement_prices(client, [_pos("ESM26")], date(2026, 6, 5)))
        assert out == {}

    def test_fetch_failure_skips_that_contract(self) -> None:
        out = asyncio.run(
            gather_settlement_prices(_RaisingClient(), [_pos("ESM26")], date(2026, 6, 5))
        )
        assert out == {}

    def test_dedupes_repeated_contract_ids(self) -> None:
        client = _MockFuturesClient(price=500_000)
        out = asyncio.run(
            gather_settlement_prices(client, [_pos("ESM26"), _pos("ESM26")], date(2026, 6, 5))
        )
        assert out == {"ESM26": 500_000}
        assert len(client.calls) == 1


class TestBuildAndSettle:
    def test_settle_publishes_event_with_canonical_instrument_id(self) -> None:
        bus = SettlementBus()
        events: list = []
        bus.subscribe_mtm(type("L", (), {"on_mark_to_market": lambda self, e: events.append(e)})())

        settler = build_mtm_settler(bus, price_by_contract={"ESM26": 510_000})
        # prior = avg_entry 500000, settle 510000, +10000 * 1 * mult 50 = 500_000c P&L
        published = settler.settle([_pos("ESM26", multiplier=50)], date(2026, 6, 5))

        assert len(published) == 1 and len(events) == 1
        ev = events[0]
        assert ev.instrument_id == "future:cme:ESM26"
        assert ev.daily_pnl_cents == (510_000 - 500_000) * 1 * 50
        assert isinstance(settler, MarkToMarketSettler)

    def test_non_futures_position_skipped(self) -> None:
        bus = SettlementBus()
        settler = build_mtm_settler(bus, price_by_contract={"AAPL": 18_000})
        assert settler.settle([_pos("AAPL")], date(2026, 6, 5)) == []


class TestProducerToConsumerIntegration:
    def test_big_daily_loss_settle_enqueues_ticket(self, tmp_path) -> None:
        """End-to-end: pre-gather → settle → MTM event → MtmAnomalySubscriber
        enqueues a HYPOTHESIS ticket (the full FLY-2 producer + FLY-1b consumer)."""
        from sibyl.learning.anomaly_to_ticket import MtmAnomalySubscriber

        class _Q:
            def __init__(self) -> None:
                self.tickets: list = []

            def enqueue(self, kind, payload, *, caused_by_lesson_id=None):  # noqa: ANN001
                self.tickets.append((kind, payload))
                return len(self.tickets)

        class _Dedup:
            def is_recently_seen(self, *a, **k):  # noqa: ANN002, ANN003
                return None

            def count_in_window(self, *a, **k):  # noqa: ANN002, ANN003
                return None

            def record(self, **k):  # noqa: ANN003
                return None

        bus = SettlementBus()
        queue = _Q()
        bus.subscribe_mtm(
            MtmAnomalySubscriber(
                queue=queue, dedup_store=_Dedup(), state_path=str(tmp_path / "m.json")
            )
        )
        # A held ES long that settled 1000 points (×$50 = -$50k) below entry.
        settler = build_mtm_settler(bus, price_by_contract={"ESM26": 400_000})
        settler.settle([_pos("ESM26", multiplier=50)], date(2026, 6, 5))

        assert len(queue.tickets) == 1
        kind, payload = queue.tickets[0]
        assert kind == "HYPOTHESIS"
        assert payload["origin"] == "mtm_drawdown"
        assert payload["instrument_id"] == "future:cme:ESM26"
