"""Tests for AnomalyToTicketSubscriber — dedup, rate limit, enqueue + audit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.learning.anomaly_dedup_store import PgDedupStore
from sibyl.learning.anomaly_to_ticket import (
    AnomalyToTicketSubscriber,
    get_subscriber,
    reset_subscriber,
    set_subscriber,
)


@pytest.fixture(autouse=True)
def _clear_singleton():
    reset_subscriber()
    yield
    reset_subscriber()


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Each test gets a unique state-file path under tmp_path.

    The subscriber's default state path is the relative ``data/anomaly_subscriber_state.json``,
    which — when tests run from the project root — points at the live
    file used by the running dashboard. Without this fixture the FIRST
    test's successful enqueue persists ``dispatched_count`` to disk,
    and every subsequent test loads it back via ``_load_state()`` →
    ``dispatched_count`` starts at 5+, ``rate_window`` is full, dedup
    keys leak across tests. CI flakes accordingly.
    """
    monkeypatch.setattr(
        AnomalyToTicketSubscriber,
        "_DEFAULT_STATE_PATH",
        str(tmp_path / "anomaly_subscriber_state.json"),
    )


def _make_subscriber(daily_cap: int = 50, dedup_store=None):
    """Subscriber with mocked queue + audit.

    Defaults to a *disabled* PgDedupStore so unit tests never attempt to
    open a real PG connection (CI runners may not have one, and the
    existing tests exercise the in-memory fallback path). Pass a custom
    store via ``dedup_store`` to exercise the PG-backed path.
    """
    queue = MagicMock()
    queue.enqueue.return_value = 42
    audit = MagicMock()
    if dedup_store is None:
        dedup_store = PgDedupStore.disabled_for_tests()
    return (
        AnomalyToTicketSubscriber(
            queue=queue,
            audit=audit,
            daily_cap=daily_cap,
            dedup_store=dedup_store,
        ),
        queue,
        audit,
    )


# ── handle() — happy path ────────────────────────────────────────────


class TestHandle:
    def test_settlement_loss_enqueues_explain(self) -> None:
        sub, queue, audit = _make_subscriber()
        ticket_id = sub.handle(
            "settlement",
            {
                "contract_id": "BTC-100K",
                "realized_pnl_cents": -5000,
                "predicted_prob": 0.7,
                "outcome": False,
                "side": "YES",
                "domain": "crypto",
            },
        )
        assert ticket_id == 42
        queue.enqueue.assert_called_once()
        args = queue.enqueue.call_args
        kind = args.args[0] if args.args else args.kwargs["kind"]
        payload = args.args[1] if len(args.args) > 1 else args.kwargs["payload"]
        assert kind == "EXPLAIN"
        assert payload["contract_id"] == "BTC-100K"
        assert payload["origin"] == "settlement_loss"
        # Audit-trail entry written with auto actor
        audit.log_operator_override.assert_called_once()
        ctx = audit.log_operator_override.call_args.kwargs["context"]
        assert ctx["actor"] == "auto:anomaly_subscriber"
        assert ctx["ticket_id"] == 42
        assert sub.dispatched_count == 1

    def test_below_threshold_no_enqueue(self) -> None:
        sub, queue, _ = _make_subscriber()
        ticket = sub.handle(
            "settlement",
            {
                "contract_id": "X",
                "realized_pnl_cents": -10,  # well below threshold
                "domain": "crypto",
            },
        )
        assert ticket is None
        queue.enqueue.assert_not_called()
        assert sub.dispatched_count == 0

    def test_unknown_event_type_returns_none(self) -> None:
        sub, queue, _ = _make_subscriber()
        assert sub.handle("not_a_real_event", {}) is None
        queue.enqueue.assert_not_called()


# ── dedup ────────────────────────────────────────────────────────────


class TestDedup:
    def test_same_payload_within_window_only_enqueues_once(self) -> None:
        sub, queue, _ = _make_subscriber()
        payload = {
            "contract_id": "BTC-100K",
            "realized_pnl_cents": -5000,
            "domain": "crypto",
        }
        sub.handle("settlement", payload)
        sub.handle("settlement", payload)
        assert queue.enqueue.call_count == 1
        assert sub.dispatched_count == 1
        assert sub.deduped_count == 1

    def test_different_contracts_both_enqueue(self) -> None:
        sub, queue, _ = _make_subscriber()
        sub.handle(
            "settlement",
            {"contract_id": "BTC", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        sub.handle(
            "settlement",
            {"contract_id": "ETH", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert queue.enqueue.call_count == 2

    def test_dedup_window_expires(self) -> None:
        sub, queue, _ = _make_subscriber()
        # First enqueue at "now"
        sub.handle(
            "settlement",
            {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        # Force the dedup record to be stale (>24h ago)
        for k in list(sub._dedup.keys()):
            sub._dedup[k] = datetime.now(UTC) - timedelta(hours=25)
        sub.handle(
            "settlement",
            {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert queue.enqueue.call_count == 2


# ── rate limit ───────────────────────────────────────────────────────


class TestRateLimit:
    def test_cap_blocks_excess_enqueues(self) -> None:
        sub, queue, _ = _make_subscriber(daily_cap=3)
        for i in range(5):
            sub.handle(
                "settlement",
                {
                    "contract_id": f"C{i}",
                    "realized_pnl_cents": -5000,
                    "domain": "crypto",
                },
            )
        # First 3 enqueue; remaining are rate-limited.
        assert queue.enqueue.call_count == 3
        assert sub.rate_limited_count == 2

    def test_rate_window_slides(self) -> None:
        sub, queue, _ = _make_subscriber(daily_cap=2)
        # Fill the budget
        sub.handle(
            "settlement",
            {"contract_id": "A", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        sub.handle(
            "settlement",
            {"contract_id": "B", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        # The 3rd would be rate-limited.
        sub.handle(
            "settlement",
            {"contract_id": "C", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert queue.enqueue.call_count == 2

        # Slide the rate window: pretend the first two events were >24h ago.
        old = datetime.now(UTC) - timedelta(hours=25)
        sub._rate_window.clear()
        sub._rate_window.append(old)
        sub._rate_window.append(old)

        # Now a new event with a fresh contract_id should pass.
        sub.handle(
            "settlement",
            {"contract_id": "D", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert queue.enqueue.call_count == 3


# ── on_settlement (SettlementBus protocol) ───────────────────────────


class TestOnSettlement:
    def test_coerces_dataclass_to_payload(self) -> None:
        sub, queue, _ = _make_subscriber()
        ev = MagicMock()
        ev.contract_id = "X"
        ev.realized_pnl_cents = -5000
        ev.predicted_prob = 0.6
        ev.outcome = False
        ev.side = "YES"
        ev.domain = "crypto"
        ev.settled_at = datetime(2026, 4, 26, tzinfo=UTC)
        sub.on_settlement(ev)
        queue.enqueue.assert_called_once()
        payload = queue.enqueue.call_args.args[1]
        assert payload["contract_id"] == "X"
        assert payload["loss_cents"] == 5000
        assert payload["settled_at"] == "2026-04-26T00:00:00+00:00"


# ── failure modes ────────────────────────────────────────────────────


class TestFailureModes:
    def test_router_exception_does_not_propagate(self) -> None:
        sub, queue, _ = _make_subscriber()
        # Pass a payload that will cause a non-router-handled error if any
        # downstream code dereferences fields strangely. The router itself
        # is defensive but we want to confirm the subscriber stays alive
        # even on exotic inputs.
        result = sub.handle("settlement", {"contract_id": object()})  # type: ignore[arg-type]
        # Exotic input → router returns None (validation), not a raise.
        assert result is None
        queue.enqueue.assert_not_called()

    def test_queue_failure_returns_none_no_audit(self) -> None:
        sub, queue, audit = _make_subscriber()
        queue.enqueue.side_effect = RuntimeError("PG down")
        result = sub.handle(
            "settlement",
            {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert result is None
        # Dedup state must NOT update on failed enqueue — retry-friendly.
        assert sub.dispatched_count == 0
        # Audit not called when enqueue failed.
        audit.log_operator_override.assert_not_called()

    def test_audit_failure_does_not_break_enqueue(self) -> None:
        sub, queue, audit = _make_subscriber()
        audit.log_operator_override.side_effect = RuntimeError("audit down")
        ticket = sub.handle(
            "settlement",
            {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        # Enqueue succeeded even though audit failed.
        assert ticket == 42
        assert sub.dispatched_count == 1


# ── singleton ────────────────────────────────────────────────────────


class TestSingleton:
    def test_get_returns_none_when_unset(self) -> None:
        assert get_subscriber() is None

    def test_set_then_get(self) -> None:
        s = AnomalyToTicketSubscriber(
            queue=MagicMock(),
            audit=MagicMock(),
            dedup_store=PgDedupStore.disabled_for_tests(),
        )
        set_subscriber(s)
        assert get_subscriber() is s


# ── PG-backed dedup store ────────────────────────────────────────────


class _FakeDedupStore:
    """In-memory fake of PgDedupStore. Returns deterministic answers
    keyed off a shared dict so two subscribers can simulate two
    processes pointing at the same PG instance."""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self.record_calls = 0

    def is_recently_seen(self, key: str, window_s: int) -> bool | None:
        ts = self.records.get(key, {}).get("enqueued_at")
        if ts is None:
            return False
        return (datetime.now(UTC) - ts).total_seconds() < window_s

    def count_in_window(self, window_s: int) -> int | None:
        cutoff = datetime.now(UTC) - timedelta(seconds=window_s)
        return sum(1 for r in self.records.values() if r["enqueued_at"] >= cutoff)

    def record(self, *, key, ticket_id, kind=None, origin=None, payload=None, now=None) -> bool:
        self.record_calls += 1
        self.records[key] = {
            "enqueued_at": now or datetime.now(UTC),
            "ticket_id": ticket_id,
            "kind": kind,
            "origin": origin,
            "payload": payload,
        }
        return True


class TestPgBackedDedup:
    def test_record_written_on_successful_enqueue(self) -> None:
        store = _FakeDedupStore()
        sub, _queue, _ = _make_subscriber(dedup_store=store)
        sub.handle(
            "settlement",
            {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert store.record_calls == 1
        (key, row) = next(iter(store.records.items()))
        assert row["ticket_id"] == 42
        assert row["origin"] == "settlement_loss"

    def test_pg_dedup_blocks_second_subscriber(self) -> None:
        """Cross-process consistency — two subscribers sharing one PG
        instance must not both enqueue the same anomaly."""
        store = _FakeDedupStore()
        sub_a, queue_a, _ = _make_subscriber(dedup_store=store)
        sub_b, queue_b, _ = _make_subscriber(dedup_store=store)

        payload = {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"}
        sub_a.handle("settlement", payload)
        # In-memory dedup on sub_b alone wouldn't catch this (different
        # instance). PG-backed dedup must.
        sub_b.handle("settlement", payload)

        assert queue_a.enqueue.call_count == 1
        assert queue_b.enqueue.call_count == 0
        assert sub_b.deduped_count == 1

    def test_pg_rate_limit_blocks_second_subscriber(self) -> None:
        store = _FakeDedupStore()
        sub_a, queue_a, _ = _make_subscriber(daily_cap=2, dedup_store=store)
        sub_b, queue_b, _ = _make_subscriber(daily_cap=2, dedup_store=store)

        sub_a.handle(
            "settlement",
            {"contract_id": "A", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        sub_a.handle(
            "settlement",
            {"contract_id": "B", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        # Cap of 2 reached via sub_a. sub_b should see the PG count and bail.
        sub_b.handle(
            "settlement",
            {"contract_id": "C", "realized_pnl_cents": -5000, "domain": "crypto"},
        )
        assert queue_a.enqueue.call_count == 2
        assert queue_b.enqueue.call_count == 0
        assert sub_b.rate_limited_count == 1

    def test_pg_failure_falls_back_to_in_memory(self) -> None:
        """If PG queries return None (unavailable), the subscriber must
        keep working off the in-memory dedup window — same as today."""

        class _DownStore:
            def is_recently_seen(self, key, window_s):
                return None

            def count_in_window(self, window_s):
                return None

            def record(self, **_kw):
                return False

        sub, queue, _ = _make_subscriber(dedup_store=_DownStore())
        payload = {"contract_id": "X", "realized_pnl_cents": -5000, "domain": "crypto"}
        sub.handle("settlement", payload)
        # In-memory dedup catches the repeat even though PG is "down".
        sub.handle("settlement", payload)
        assert queue.enqueue.call_count == 1
        assert sub.deduped_count == 1


class TestDriftPriorityThreading:
    """W7.2: drift_route emits a priority based on PSI band; the
    subscriber must lift it into ResearchQueue.enqueue(priority=...)."""

    def test_low_band_priority_2(self) -> None:
        sub, queue, _ = _make_subscriber()
        sub.handle(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "intangibles_to_assets",
                "psi": 0.15,
                "model": "equities_v7",
            },
        )
        queue.enqueue.assert_called_once()
        assert queue.enqueue.call_args.kwargs["priority"] == 2

    def test_medium_band_priority_4(self) -> None:
        sub, queue, _ = _make_subscriber()
        sub.handle(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "f",
                "psi": 0.25,
                "model": "equities_v7",
            },
        )
        assert queue.enqueue.call_args.kwargs["priority"] == 4

    def test_high_band_priority_7(self) -> None:
        sub, queue, _ = _make_subscriber()
        sub.handle(
            "drift_detected",
            {
                "domain": "equities",
                "feature": "f",
                "psi": 0.45,
                "model": "equities_v7",
            },
        )
        assert queue.enqueue.call_args.kwargs["priority"] == 7

    def test_no_priority_kwarg_for_non_drift(self) -> None:
        """Other event kinds (settlement, flash_crash) don't emit
        priority in their payload, so enqueue gets called without it
        and ResearchQueue's default (5) applies."""
        sub, queue, _ = _make_subscriber()
        sub.handle(
            "settlement",
            {
                "contract_id": "BTC",
                "realized_pnl_cents": -5000,
                "domain": "crypto",
            },
        )
        assert "priority" not in queue.enqueue.call_args.kwargs
