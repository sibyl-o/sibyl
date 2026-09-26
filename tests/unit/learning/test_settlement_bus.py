"""Tests for settlement event bus — pub/sub for settlement outcomes."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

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


class TestMeasurementChannel:
    """ADR-021 #52-weather: the parallel MEASUREMENT channel. Forecast-only outcomes
    reach ONLY ``subscribe_measurement`` subscribers (ledger back-fill + scoreboard),
    never the main-channel money/validator/anomaly/drift/domain subscribers."""

    def test_publish_measurement_reaches_only_measurement_subscribers(self):
        bus = SettlementBus()
        main: list[SettlementEvent] = []
        meas: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(main))  # main channel only
        bus.subscribe_measurement(_ListSubscriber(meas))  # measurement channel only
        bus.publish_measurement(_event(domain="weather"))
        assert len(meas) == 1  # measurement sub got the forecast outcome
        assert main == []  # main subs are NOT polluted

    def test_main_publish_does_not_reach_measurement_only_subscribers(self):
        bus = SettlementBus()
        main: list[SettlementEvent] = []
        meas: list[SettlementEvent] = []
        bus.subscribe(_ListSubscriber(main))
        bus.subscribe_measurement(_ListSubscriber(meas))
        bus.publish(_event())  # a real (traded) settlement
        assert len(main) == 1
        assert meas == []  # a measurement-only subscriber never sees real settlements

    def test_subscriber_on_both_channels_gets_both(self):
        # The ledger + scoreboard subscribe to BOTH (real settlements + forecast outcomes).
        bus = SettlementBus()
        got: list[SettlementEvent] = []
        sub = _ListSubscriber(got)
        bus.subscribe(sub)
        bus.subscribe_measurement(sub)
        bus.publish(_event())
        bus.publish_measurement(_event(domain="weather"))
        assert len(got) == 2

    def test_measurement_subscriber_exception_is_isolated(self):
        bus = SettlementBus()
        got: list[SettlementEvent] = []
        bus.subscribe_measurement(_ExplodingSubscriber())
        bus.subscribe_measurement(_ListSubscriber(got))
        bus.publish_measurement(_event(domain="weather"))  # must not raise
        assert len(got) == 1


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


# ── Persistence + overflow tests (audit H-I5 regression guards) ──


class TestPersistence:
    def test_overflow_drops_increment_counter(self, tmp_path):
        """Audit H-I5: retry queue silently dropped events at maxlen.
        Now we count drops and log CRITICAL."""
        bus = SettlementBus(persistence_path=tmp_path / "retry.jsonl")
        bus.subscribe(_ExplodingSubscriber())
        # Bypass retry logic and use _enqueue_retry directly to test overflow
        # behavior (publishing 1001 real events would be slow).
        for i in range(bus._MAX_RETRY_QUEUE + 5):
            with bus._lock:
                bus._enqueue_retry(_event(), _ExplodingSubscriber(), 1)
        assert bus.total_overflow_drops == 5, (
            f"Expected 5 overflow drops, got {bus.total_overflow_drops}"
        )
        assert bus.retry_queue_depth == bus._MAX_RETRY_QUEUE

    def test_persistence_round_trip(self, tmp_path):
        """Events surviving a bus restart should be recoverable via replay."""
        persist_file = tmp_path / "retry.jsonl"
        # First bus instance: subscribe + publish to exploding subscriber
        bus1 = SettlementBus(persistence_path=persist_file)
        bus1.subscribe(_ExplodingSubscriber())
        event = _event(predicted_prob=0.77)
        bus1.publish(event)
        assert bus1.retry_queue_depth == 1
        # File should exist with the pending event
        assert persist_file.exists()

        # Simulate restart: new bus instance reads the file
        bus2 = SettlementBus(persistence_path=persist_file)
        recovered = bus2.replay_events()
        assert len(recovered) == 1
        assert recovered[0].contract_id == "TEST-01"
        assert recovered[0].predicted_prob == 0.77
        # File is cleared after successful read
        assert not persist_file.exists()

    def test_replay_preserves_optional_fields(self, tmp_path):
        """A crash-restart must not strip trace_id/side_known OR bracket geometry
        from a persisted event (asdict serializes all of them)."""
        persist_file = tmp_path / "retry.jsonl"
        bus1 = SettlementBus(persistence_path=persist_file)
        bus1.subscribe(_ExplodingSubscriber())
        event = SettlementEvent(
            contract_id="KXETH-26JUN0213-B2080",
            predicted_prob=0.11,
            outcome=False,
            realized_pnl_cents=0,
            side="yes",
            domain="crypto",
            settled_at=datetime.now(UTC),
            trace_id="abc123def456",
            side_known=False,
            strike_type="between",
            floor_strike=2070.0,
            cap_strike=2089.99,
        )
        bus1.publish(event)
        recovered = SettlementBus(persistence_path=persist_file).replay_events()
        assert len(recovered) == 1
        r = recovered[0]
        assert r.trace_id == "abc123def456"
        assert r.side_known is False
        assert r.strike_type == "between"
        assert r.floor_strike == 2070.0
        assert r.cap_strike == 2089.99

    def test_replay_preserves_quantity(self, tmp_path):
        """WS-3: dropping ``quantity`` on crash-restart replay would strip the fee
        input and re-open the cost_cents-NULL hole the field exists to close."""
        persist_file = tmp_path / "retry.jsonl"
        bus1 = SettlementBus(persistence_path=persist_file)
        bus1.subscribe(_ExplodingSubscriber())
        event = SettlementEvent(
            contract_id="KXMLBGAME-26AUG05-SEA",
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=400,
            side="yes",
            domain="mlb",
            settled_at=datetime.now(UTC),
            quantity=25,
        )
        bus1.publish(event)
        recovered = SettlementBus(persistence_path=persist_file).replay_events()
        assert len(recovered) == 1
        assert recovered[0].quantity == 25

    def test_replay_preserves_settle_reason(self, tmp_path):
        """#2349: dropping ``settle_reason`` on crash-restart replay would land a
        venue-copied position settle with NULL, read as a verdict we derived."""
        persist_file = tmp_path / "retry.jsonl"
        bus1 = SettlementBus(persistence_path=persist_file)
        bus1.subscribe(_ExplodingSubscriber())
        event = SettlementEvent(
            contract_id="KXHIGHDEN-26SEP23-B80.5",
            predicted_prob=0.6,
            outcome=False,
            realized_pnl_cents=-324,
            side="yes",
            domain="weather",
            settled_at=datetime.now(UTC),
            settle_reason="venue_determination",
        )
        bus1.publish(event)
        recovered = SettlementBus(persistence_path=persist_file).replay_events()
        assert len(recovered) == 1
        assert recovered[0].settle_reason == "venue_determination"

    def test_stats_includes_all_metrics(self, tmp_path):
        bus = SettlementBus(persistence_path=tmp_path / "retry.jsonl")
        bus.subscribe(_ExplodingSubscriber())
        bus.publish(_event())
        stats = bus.stats()
        assert stats["subscriber_count"] == 1
        assert stats["total_failures"] == 1
        assert stats["retry_queue_depth"] == 1
        assert stats["retry_queue_capacity"] == 1000
        assert stats["total_overflow_drops"] == 0

    def test_no_persistence_when_path_not_configured(self):
        """Default bus (no persistence_path) should work as before."""
        bus = SettlementBus()
        bus.subscribe(_ExplodingSubscriber())
        bus.publish(_event())
        # No file created, but retry queue still works
        assert bus.retry_queue_depth == 1


class TestCoerceQuantity:
    """Panel backfill (2026-08-06): the ONE sanitizer for every ingress path."""

    def test_valid_positive_int_passes(self):
        from sibyl.learning.settlement_bus import coerce_quantity

        assert coerce_quantity(25) == 25

    def test_everything_unprovable_is_none(self):
        from sibyl.learning.settlement_bus import coerce_quantity

        for bad in (True, False, 0, -3, 2.0, "12", None, [12]):
            assert coerce_quantity(bad) is None, bad

    def test_replay_coerces_corrupt_store_bytes(self, tmp_path):
        # A hand-edited/corrupt retry row with quantity=true must rehydrate as
        # None, matching the live emit's guard (asymmetric ingress was the flag).
        import json

        persist_file = tmp_path / "retry.jsonl"
        bus1 = SettlementBus(persistence_path=persist_file)
        bus1.subscribe(_ExplodingSubscriber())
        bus1.publish(_event())
        raw = json.loads(persist_file.read_text().strip())
        raw["event"]["quantity"] = True
        persist_file.write_text(json.dumps(raw) + "\n")
        recovered = SettlementBus(persistence_path=persist_file).replay_events()
        assert len(recovered) == 1
        assert recovered[0].quantity is None


# ---------------------------------------------------------------------------
# prob_yes — the YES-space normalization (#1682, the settle-path side-flip)
# ---------------------------------------------------------------------------


class TestProbYes:
    def _event(self, prob: float, side: str, side_known: bool = True) -> SettlementEvent:
        return SettlementEvent(
            contract_id="T-1",
            predicted_prob=prob,
            outcome=True,
            realized_pnl_cents=0,
            side=side,
            domain="nfl",
            settled_at=datetime.now(UTC),
            side_known=side_known,
        )

    def test_yes_side_passes_through(self) -> None:
        assert self._event(0.69, "yes").prob_yes == 0.69

    def test_no_side_flips_to_yes_space(self) -> None:
        """The core of #1682: P(NO pays) = 0.69 means P(YES) = 0.31."""
        assert self._event(0.69, "no").prob_yes == pytest.approx(0.31)

    def test_case_and_whitespace_insensitive(self) -> None:
        assert self._event(0.7, " NO ").prob_yes == pytest.approx(0.3)
        assert self._event(0.7, "YES").prob_yes == 0.7

    def test_unknown_side_returns_none_not_a_guess(self) -> None:
        """side_known=False means the space is unknowable. A consumer must
        skip the row; guessing either way corrupts whichever stat consumes it."""
        assert self._event(0.7, "yes", side_known=False).prob_yes is None

    def test_non_binary_side_vocabulary_is_never_flipped(self) -> None:
        """Only an explicit "no" flips. The observe-only ledger republishes
        hardcode side="yes" with a contract-space forecast, and non-binary
        domains use other vocabularies (e.g. BUY/SELL) that must pass through."""
        assert self._event(0.7, "BUY").prob_yes == 0.7
        assert self._event(0.7, "").prob_yes == 0.7
