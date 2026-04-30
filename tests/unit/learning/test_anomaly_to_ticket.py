"""Tests for AnomalyToTicketSubscriber — dedup, rate limit, enqueue + audit."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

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


def _make_subscriber(daily_cap: int = 50):
    """Subscriber with mocked queue + audit."""
    queue = MagicMock()
    queue.enqueue.return_value = 42
    audit = MagicMock()
    return (
        AnomalyToTicketSubscriber(queue=queue, audit=audit, daily_cap=daily_cap),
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
        s = AnomalyToTicketSubscriber(queue=MagicMock(), audit=MagicMock())
        set_subscriber(s)
        assert get_subscriber() is s
