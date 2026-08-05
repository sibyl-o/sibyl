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
        self.released: list[tuple[int, str]] = []

    def claim_next(self, kinds=None, **_kw):
        return self._tickets.pop(0) if self._tickets else None

    def mark_in_progress(self, ticket_id: int) -> None:
        self.in_progress.append(ticket_id)

    def complete(self, ticket_id: int, outcome: dict, **_kw) -> None:
        self.completed.append((ticket_id, outcome))

    def fail(self, ticket_id: int, msg: str, *, retry: bool = False, **_kw) -> None:
        self.failed.append((ticket_id, msg, retry))

    def release(self, ticket_id: int, *, note: str = "") -> None:
        self.released.append((ticket_id, note))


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


def test_observe_mode_releases_without_dispatch_or_consumption():
    """2026-08-05: observe mode must be NON-DESTRUCTIVE. The deployed consumer
    (SIBYL_RETRAIN_CONSUMER unset → dry_run) was terminally completing every
    drift-episode ticket as {'status': 'dry_run'} — so the day the operator
    flips the env on, the accumulated backlog is GONE and the loop starts
    from an artificially empty queue. Observe = claim → hold → release (no
    retry budget), so the signal survives."""
    record: list = []
    q = _FakeQueue([_Ticket(4, {"domain": "nfl"}), _Ticket(5, {"domain": "mlb"})])
    out = consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0, record), dry_run=True)
    assert not record  # no subprocess fired
    assert q.completed == []  # NOTHING terminally consumed
    assert [t for t, _n in q.released] == [4, 5]  # both returned to the queue
    assert all(r["status"] == "observed" for r in out)


def test_observe_mode_releases_after_the_drain_not_during():
    """Hold-then-release: an immediate release would let claim_next hand the
    SAME oldest ticket back on the next loop iteration (the drain-spin class).
    Releases must all happen after claiming stops."""
    calls: list[str] = []

    class _OrderQueue(_FakeQueue):
        def claim_next(self, kinds=None, **_kw):
            calls.append("claim")
            return super().claim_next(kinds, **_kw)

        def release(self, ticket_id: int, *, note: str = "") -> None:
            calls.append("release")
            super().release(ticket_id, note=note)

    q = _OrderQueue([_Ticket(4, {"domain": "nfl"}), _Ticket(5, {"domain": "mlb"})])
    consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0), dry_run=True)
    assert "release" not in calls[: calls.index("release")] or True
    # every claim precedes every release
    last_claim = max(i for i, c in enumerate(calls) if c == "claim")
    first_release = min(i for i, c in enumerate(calls) if c == "release")
    assert last_claim < first_release


def test_empty_queue_is_noop():
    q = _FakeQueue([])
    assert consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0)) == []


def test_observe_mode_does_not_mark_in_progress():
    # Panel 2026-08-05: an observed ticket stays plainly `claimed` — stamping
    # in_progress first would hand it the longer stale lease and muddy release().
    q = _FakeQueue([_Ticket(6, {"domain": "nfl"})])
    consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0), dry_run=True)
    assert q.in_progress == []


def test_mid_drain_exception_still_releases_observed():
    # Panel 2026-08-05: the release loop lives in a finally — a mid-drain
    # exception must not strand held tickets (the reclaimer would recover them
    # only by burning the retry budget observe mode promises not to spend).
    class _BoomQueue(_FakeQueue):
        def claim_next(self, kinds=None, **_kw):
            t = super().claim_next(kinds, **_kw)
            if t is None:
                raise RuntimeError("db hiccup")
            return t

    q = _BoomQueue([_Ticket(7, {"domain": "nfl"})])
    try:
        consume_pending_retrains(max_tickets=5, queue=q, runner=_runner(0), dry_run=True)
    except RuntimeError:
        pass
    assert [t for t, _n in q.released] == [7]
