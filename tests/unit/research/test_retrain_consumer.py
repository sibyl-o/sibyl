"""Tests for the RETRAIN ticket consumer (drift → retrain loop)."""

from __future__ import annotations

from types import SimpleNamespace

from sibyl.research.retrain_consumer import consume_pending_retrains


class _Ticket:
    def __init__(self, ticket_id: int, payload: dict) -> None:
        self.ticket_id = ticket_id
        self.payload = payload


class _FakeQueue:
    """In-memory ResearchQueue double recording lifecycle calls."""

    def __init__(self, tickets: list[_Ticket]) -> None:
        self._tickets = list(tickets)
        self.in_progress: list[int] = []
        self.completed: list[tuple[int, dict]] = []
        self.failed: list[tuple[int, str, bool]] = []

    def claim_next(self, kinds=None, **_kw):
        return self._tickets.pop(0) if self._tickets else None

    def mark_in_progress(self, ticket_id: int) -> None:
        self.in_progress.append(ticket_id)

    def complete(self, ticket_id: int, outcome: dict, **_kw) -> None:
        self.completed.append((ticket_id, outcome))

    def fail(self, ticket_id: int, msg: str, *, retry: bool = False, **_kw) -> None:
        self.failed.append((ticket_id, msg, retry))


def _runner(returncode: int = 0, record: list | None = None):
    def run(cmd, **_kw):
        if record is not None:
            record.append(cmd)
        return SimpleNamespace(
            returncode=returncode, stdout="", stderr="boom" if returncode else ""
        )

    return run


def test_dispatches_autopilot_retrain_and_completes():
    record: list = []
    q = _FakeQueue([_Ticket(1, {"domain": "equities", "trigger": "drift_gate"})])
    out = consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0, record))
    assert q.completed and q.completed[0][0] == 1
    assert out[0]["status"] == "retrained"
    # it actually dispatched the per-domain autopilot retrain
    assert record == [["uv", "run", "sibyl", "autopilot", "retrain", "--domain", "equities"]]


def test_unknown_domain_rejected_without_retry():
    q = _FakeQueue([_Ticket(2, {"domain": "bogus"})])
    consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0))
    assert q.failed and q.failed[0][0] == 2
    assert q.failed[0][2] is False  # retry=False — a bad domain must not spin


def test_retrain_failure_requeues():
    q = _FakeQueue([_Ticket(3, {"domain": "mlb"})])
    consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(1))
    assert q.failed and q.failed[0][2] is True  # retry=True on a transient train failure


def test_dry_run_completes_without_dispatch():
    record: list = []
    q = _FakeQueue([_Ticket(4, {"domain": "nfl"})])
    consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0, record), dry_run=True)
    assert q.completed and not record  # no subprocess fired in dry-run


def test_empty_queue_is_noop():
    q = _FakeQueue([])
    assert consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0)) == []
