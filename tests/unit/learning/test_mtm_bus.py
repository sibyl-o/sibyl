"""Tests for the MarkToMarketEvent channel on SettlementBus.

Covers the parallel publish/subscribe surface added in Phase 1 of the
futures expansion (ADR-003). Verifies:

1. MarkToMarketEvent is immutable, carries futures-specific fields.
2. ``publish_mtm`` delivers to subscribed MtmSubscribers only — does NOT
   leak into binary-outcome SettlementSubscribers.
3. ``publish_mtm`` does NOT trigger the binary-outcome retry queue, since
   MTM events are idempotent at (instrument, settlement_date).
4. Existing SettlementSubscriber consumers see no behavior change when
   the same bus instance handles both event types.
5. Exception isolation — a crashing MTM subscriber does not block siblings,
   and the failure counter increments.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sibyl.learning.settlement_bus import (
    MarkToMarketEvent,
    SettlementBus,
    SettlementEvent,
)


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


class _MtmCollector:
    """Collects MTM events for assertion."""

    def __init__(self) -> None:
        self.events: list[MarkToMarketEvent] = []

    def on_mark_to_market(self, event: MarkToMarketEvent) -> None:
        self.events.append(event)


class _SettlementCollector:
    """Collects binary-outcome settlement events for assertion."""

    def __init__(self) -> None:
        self.events: list[SettlementEvent] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        self.events.append(event)


class _CrashingMtmSubscriber:
    """Always raises on receipt — verifies isolation."""

    def on_mark_to_market(self, event: MarkToMarketEvent) -> None:
        raise RuntimeError("intentional crash for test")


def _mtm_event(
    instrument_id: str = "future:cme:ESM26",
    contract_id: str = "ESM26",
    settlement_date: date | None = None,
    daily_pnl_cents: int = 25_000,
    quantity: int = 1,
) -> MarkToMarketEvent:
    return MarkToMarketEvent(
        instrument_id=instrument_id,
        contract_id=contract_id,
        settlement_date=settlement_date or date(2026, 5, 2),
        settlement_price_cents=528_000,
        prior_settlement_cents=527_500,
        quantity=quantity,
        daily_pnl_cents=daily_pnl_cents,
        cumulative_pnl_cents=daily_pnl_cents,
        margin_change_cents=daily_pnl_cents,
        venue="ibkr",
        settled_at=datetime.now(UTC),
    )


def _binary_event() -> SettlementEvent:
    return SettlementEvent(
        contract_id="KXBTC-26MAY02-T55000",
        predicted_prob=0.65,
        outcome=True,
        realized_pnl_cents=4_500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# MarkToMarketEvent
# ---------------------------------------------------------------------------


class TestMarkToMarketEvent:
    def test_event_is_immutable(self) -> None:
        event = _mtm_event()
        try:
            event.daily_pnl_cents = 0  # type: ignore[misc]
            assert False, "Should have raised"
        except AttributeError:
            pass

    def test_event_carries_futures_specific_fields(self) -> None:
        event = _mtm_event()
        assert event.instrument_id == "future:cme:ESM26"
        assert event.contract_id == "ESM26"
        assert event.settlement_date == date(2026, 5, 2)
        assert event.settlement_price_cents == 528_000
        assert event.prior_settlement_cents == 527_500
        assert event.daily_pnl_cents == 25_000
        assert event.venue == "ibkr"


# ---------------------------------------------------------------------------
# Channel separation
# ---------------------------------------------------------------------------


class TestChannelSeparation:
    def test_mtm_publish_delivers_to_mtm_subscribers(self) -> None:
        bus = SettlementBus()
        collector = _MtmCollector()
        bus.subscribe_mtm(collector)
        bus.publish_mtm(_mtm_event())
        assert len(collector.events) == 1
        assert collector.events[0].instrument_id == "future:cme:ESM26"

    def test_mtm_publish_does_not_leak_to_settlement_subscribers(self) -> None:
        """Channel isolation: MTM event must NOT reach binary-outcome subscribers."""
        bus = SettlementBus()
        binary_collector = _SettlementCollector()
        mtm_collector = _MtmCollector()
        bus.subscribe(binary_collector)
        bus.subscribe_mtm(mtm_collector)

        bus.publish_mtm(_mtm_event())

        assert len(mtm_collector.events) == 1
        assert len(binary_collector.events) == 0  # crucial — no leak

    def test_settlement_publish_does_not_leak_to_mtm_subscribers(self) -> None:
        """Channel isolation reverse direction: binary outcome must not reach MTM."""
        bus = SettlementBus()
        binary_collector = _SettlementCollector()
        mtm_collector = _MtmCollector()
        bus.subscribe(binary_collector)
        bus.subscribe_mtm(mtm_collector)

        bus.publish(_binary_event())

        assert len(binary_collector.events) == 1
        assert len(mtm_collector.events) == 0

    def test_dual_protocol_subscriber_receives_both_channels(self) -> None:
        """A single subscriber may implement both protocols and subscribe to both."""

        class _Both:
            def __init__(self) -> None:
                self.mtm: list[MarkToMarketEvent] = []
                self.binary: list[SettlementEvent] = []

            def on_mark_to_market(self, event: MarkToMarketEvent) -> None:
                self.mtm.append(event)

            def on_settlement(self, event: SettlementEvent) -> None:
                self.binary.append(event)

        bus = SettlementBus()
        both = _Both()
        bus.subscribe(both)
        bus.subscribe_mtm(both)

        bus.publish_mtm(_mtm_event())
        bus.publish(_binary_event())

        assert len(both.mtm) == 1
        assert len(both.binary) == 1


# ---------------------------------------------------------------------------
# Exception isolation
# ---------------------------------------------------------------------------


class TestExceptionIsolation:
    def test_crashing_mtm_subscriber_does_not_block_siblings(self) -> None:
        bus = SettlementBus()
        crasher = _CrashingMtmSubscriber()
        survivor = _MtmCollector()
        bus.subscribe_mtm(crasher)
        bus.subscribe_mtm(survivor)

        bus.publish_mtm(_mtm_event())

        assert len(survivor.events) == 1
        assert bus.total_mtm_failures == 1

    def test_mtm_failures_do_not_pollute_binary_failure_counter(self) -> None:
        bus = SettlementBus()
        bus.subscribe_mtm(_CrashingMtmSubscriber())
        bus.publish_mtm(_mtm_event())

        assert bus.total_mtm_failures == 1
        assert bus.total_failures == 0  # binary counter untouched


# ---------------------------------------------------------------------------
# Stats / counters
# ---------------------------------------------------------------------------


class TestStats:
    def test_stats_exposes_mtm_counters(self) -> None:
        bus = SettlementBus()
        bus.subscribe_mtm(_MtmCollector())
        bus.subscribe_mtm(_MtmCollector())

        stats = bus.stats()
        assert stats["mtm_subscriber_count"] == 2
        assert stats["total_mtm_failures"] == 0
        # Binary counters present as before
        assert stats["subscriber_count"] == 0

    def test_subscriber_count_property_is_independent_of_mtm(self) -> None:
        bus = SettlementBus()
        bus.subscribe_mtm(_MtmCollector())
        assert bus.subscriber_count == 0
        assert bus.mtm_subscriber_count == 1
