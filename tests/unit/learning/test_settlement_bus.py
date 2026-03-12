"""Tests for settlement event bus — pub/sub for settlement outcomes."""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


def _event(
    predicted_prob: float = 0.65,
    outcome: bool = True,
    domain: str = "crypto",
) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestSettlementEvent:
    def test_event_is_immutable(self):
        event = _event()
        assert event.predicted_prob == 0.65
        assert event.outcome is True
        try:
            event.predicted_prob = 0.5  # type: ignore[misc]
            assert False, "Should have raised"
        except AttributeError:
            pass

    def test_event_fields(self):
        event = _event(predicted_prob=0.4, outcome=False, domain="nfl")
        assert event.domain == "nfl"
        assert event.outcome is False
        assert event.predicted_prob == 0.4
        assert event.side == "YES"
        assert event.realized_pnl_cents == 500


class TestSettlementBus:
    def test_publish_delivers_to_subscriber(self):
        bus = SettlementBus()
        received: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(received))
        bus.publish(_event())
        assert len(received) == 1
        assert received[0].contract_id == "TEST-01"

    def test_publish_delivers_to_multiple_subscribers(self):
        bus = SettlementBus()
        received_a: list[SettlementEvent] = []
        received_b: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(received_a))
        bus.subscribe(_ListSubscriber(received_b))
        bus.publish(_event())
        assert len(received_a) == 1
        assert len(received_b) == 1

    def test_publish_no_subscribers_is_noop(self):
        bus = SettlementBus()
        bus.publish(_event())

    def test_subscriber_exception_does_not_block_others(self):
        bus = SettlementBus()
        received: list[SettlementEvent] = []
        bus.subscribe(_ExplodingSubscriber())
        bus.subscribe(_ListSubscriber(received))
        bus.publish(_event())
        assert len(received) == 1

    def test_subscriber_count(self):
        bus = SettlementBus()
        assert bus.subscriber_count == 0
        bus.subscribe(_ListSubscriber([]))
        assert bus.subscriber_count == 1


class _ListSubscriber:
    """Test subscriber that appends events to a list."""

    def __init__(self, store: list[SettlementEvent]):
        self._store = store

    def on_settlement(self, event: SettlementEvent) -> None:
        self._store.append(event)


class _ExplodingSubscriber:
    """Test subscriber that always raises."""

    def on_settlement(self, event: SettlementEvent) -> None:
        raise RuntimeError("boom")
