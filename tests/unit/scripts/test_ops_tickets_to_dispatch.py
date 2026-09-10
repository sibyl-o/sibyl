"""Tests for ops_tickets_to_dispatch — route OPS_TICKETs into the dispatch queue.

OPS_TICKET was a write-only sink (105 queued, 0 consumed); this converter feeds
them to the only meta-loop segment that ships PRs, capped + deduped (flywheel
audit #7c).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


conv = _load("ops_tickets_to_dispatch")


def _ticket(ticket_id: int, payload: dict):
    return SimpleNamespace(ticket_id=ticket_id, payload=payload)


class _FakeResearchQueue:
    def __init__(self, tickets):
        self._tickets = tickets
        self.completed: list[tuple[int, dict]] = []

    def list_tickets(self, *, status, kind, limit):
        assert status == "queued" and kind == "OPS_TICKET"
        return list(self._tickets)  # newest-first per real API

    def complete(self, ticket_id, outcome, **kwargs):
        self.completed.append((ticket_id, outcome))


class _FakeDispatchQueue:
    def __init__(self, existing_live=None):
        self._existing = existing_live or []
        self.enqueued: list[dict] = []
        self._next_id = 1000

    def list_tasks(self, *, parent_session=None, limit=50):
        return [t for t in self._existing if getattr(t, "parent_session", None) == parent_session]

    def enqueue(self, *, parent_session, subtask_brief, payload=None, priority=5):
        self._next_id += 1
        self.enqueued.append(
            {"id": self._next_id, "brief": subtask_brief, "payload": payload, "priority": priority}
        )
        return self._next_id


def _live_task(parent, status, signature):
    return SimpleNamespace(
        parent_session=parent, status=status, payload={"ops_signature": signature}
    )


class TestConvert:
    def test_routes_queued_ticket_to_dispatch(self):
        rq = _FakeResearchQueue([_ticket(1, {"origin": "kill_switch_no_playbook", "reason": "x"})])
        dq = _FakeDispatchQueue()
        outs = conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1
        assert dq.enqueued[0]["payload"]["ops_ticket_id"] == 1
        assert dq.enqueued[0]["payload"]["origin"] == "ops_ticket"
        # Pilot claim filter: every routed row is EXPLICITLY classified so a
        # pilot set (docs,tests,lint) excludes it by name, not by accident.
        assert dq.enqueued[0]["payload"]["class"] == conv.OPS_TASK_CLASS == "ops"
        # The OPS_TICKET is completed (routed) so it leaves the queue.
        assert rq.completed and rq.completed[0][0] == 1
        assert rq.completed[0][1]["routed_to_dispatch"] == dq.enqueued[0]["id"]
        assert outs[0].dispatch_id is not None

    def test_respects_max_convert(self):
        rq = _FakeResearchQueue([_ticket(i, {"origin": "o", "reason": f"r{i}"}) for i in range(5)])
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=2, max_active=10, dry_run=False)
        assert len(dq.enqueued) == 2

    def test_respects_max_active_capacity(self):
        # 4 live ops tasks already; max_active=5 → only 1 more may convert.
        existing = [_live_task(conv._PARENT_SESSION, "in_progress", f"sig{i}") for i in range(4)]
        rq = _FakeResearchQueue([_ticket(i, {"origin": "o", "reason": f"r{i}"}) for i in range(5)])
        dq = _FakeDispatchQueue(existing_live=existing)
        conv.run(queue=rq, dispatch=dq, max_convert=10, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1

    def test_dedups_against_live_signature(self):
        # A genuine, routable gap (cvar_breach) — not a benign-skip reason, so it
        # exercises the live-signature dedup path in isolation.
        payload = {"origin": "kill_switch_no_playbook", "reason": "cvar_breach"}
        sig = conv._signature(payload)  # domain-aware key, computed not hardcoded
        existing = [_live_task(conv._PARENT_SESSION, "queued", sig)]
        rq = _FakeResearchQueue([_ticket(7, payload)])
        dq = _FakeDispatchQueue(existing_live=existing)
        outs = conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        # No new task; the duplicate ticket is completed (deduped), not spawned.
        assert dq.enqueued == []
        assert outs[0].skip_reason.startswith("deduped")
        assert rq.completed[0][0] == 7

    def test_dedups_within_one_run(self):
        # Two queued tickets with the same signature → one task, one dedup.
        rq = _FakeResearchQueue(
            [
                _ticket(1, {"origin": "o", "reason": "same"}),
                _ticket(2, {"origin": "o", "reason": "same"}),
            ]
        )
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=5, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1  # second collapsed by live_sigs update

    def test_dry_run_mutates_nothing(self):
        rq = _FakeResearchQueue([_ticket(1, {"origin": "o", "reason": "r"})])
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=True)
        assert dq.enqueued == []
        assert rq.completed == []

    def test_enqueue_failure_is_soft(self):
        class _BoomDispatch(_FakeDispatchQueue):
            def enqueue(self, **kwargs):
                raise RuntimeError("pg down")

        rq = _FakeResearchQueue([_ticket(1, {"origin": "o", "reason": "r"})])
        dq = _BoomDispatch()
        outs = conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        assert outs[0].skip_reason.startswith("enqueue_failed")
        assert rq.completed == []  # ticket NOT completed when routing failed


class TestHelpers:
    def test_signature_is_domain_origin_reason(self):
        assert conv._signature({"domain": "crypto", "origin": "a", "reason": "b"}) == "crypto:a:b"
        assert conv._signature({"origin": "a", "reason": "b"}) == ":a:b"  # no domain
        assert conv._signature({"origin": "a", "unit": "u"}) == ":a:u"
        assert conv._signature({}) == ":ops:"

    def test_signature_distinguishes_domains(self):
        # Same gap (origin+reason) on two domains must NOT collapse — they are
        # two distinct issues (re-audit 2026-06-10).
        eq = conv._signature(
            {"domain": "equities", "origin": "kill_switch_no_playbook", "reason": "cvar_breach"}
        )
        cr = conv._signature(
            {"domain": "crypto", "origin": "kill_switch_no_playbook", "reason": "cvar_breach"}
        )
        assert eq != cr
        # Same domain + same gap still collapses (dedup still works).
        eq2 = conv._signature(
            {"domain": "equities", "origin": "kill_switch_no_playbook", "reason": "cvar_breach"}
        )
        assert eq == eq2

    def test_brief_is_self_contained(self):
        brief = conv._brief(5, {"origin": "ksi", "reason": "boom", "note": "n", "domain": "crypto"})
        assert "OPS_TICKET #5" in brief
        assert "boom" in brief
        assert "just pre-push" in brief
        assert "[needs-human]" in brief

    def test_is_benign_no_route_predicate(self):
        # The exact #1393 signature: kill_switch_no_playbook + reconciliation_escalation.
        assert conv._is_benign_no_route(
            {"origin": "kill_switch_no_playbook", "reason": "reconciliation_escalation"}
        )
        # Gated on origin AND reason — a benign reason from another origin is NOT skipped.
        assert not conv._is_benign_no_route(
            {"origin": "dashboard_audit", "reason": "reconciliation_escalation"}
        )
        # A real research gap (different reason) on the kill-switch origin is NOT skipped.
        assert not conv._is_benign_no_route(
            {"origin": "kill_switch_no_playbook", "reason": "cvar_breach"}
        )
        assert not conv._is_benign_no_route({})


# Known operator-gated benign kill-switch false-positives (the recurring
# reconciliation_escalation no-playbook trip, e.g. OPS_TICKET #1393 / trip 221)
# must be DRAINED, never routed — routing burns a whole dispatch session on a
# guaranteed no-op. The source-layer fix is the investigator's
# BENIGN_NO_FIX_REASONS (stops new tickets); this is the complementary
# consumer-side guard that clears the already-queued backlog.
class TestBenignNoRoute:
    _BENIGN = {
        "origin": "kill_switch_no_playbook",
        "reason": "reconciliation_escalation",
        "domain": "nhl",
        "trip_id": 221,
    }

    def test_benign_ticket_is_drained_not_routed(self):
        rq = _FakeResearchQueue([_ticket(1393, dict(self._BENIGN))])
        dq = _FakeDispatchQueue()
        outs = conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        # No dispatch task spawned …
        assert dq.enqueued == []
        # … but the ticket leaves the queue with an explicit, auditable outcome.
        assert rq.completed and rq.completed[0][0] == 1393
        outcome = rq.completed[0][1]
        assert outcome["routed_to_dispatch"] is None
        assert outcome["benign_skip"] == "reconciliation_escalation"
        assert outs[0].skipped
        assert outs[0].skip_reason.startswith("benign_no_route")

    def test_kill_switch_other_reason_still_routes(self):
        # A genuine kill-switch research gap (cvar_breach) must STILL become a task.
        payload = {
            "origin": "kill_switch_no_playbook",
            "reason": "cvar_breach",
            "domain": "equities",
        }
        rq = _FakeResearchQueue([_ticket(7, payload)])
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1
        assert dq.enqueued[0]["payload"]["ops_ticket_id"] == 7

    def test_benign_reason_other_origin_still_routes(self):
        # The skip is gated on origin too: reconciliation_escalation from a
        # non-killswitch origin is left to route normally.
        payload = {"origin": "dashboard_audit", "reason": "reconciliation_escalation"}
        rq = _FakeResearchQueue([_ticket(8, payload)])
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1

    def test_benign_drain_does_not_consume_convert_budget(self):
        # Two benign tickets + one real, budget of 1: the benign pair drains for
        # free and the real ticket still gets routed within budget.
        rq = _FakeResearchQueue(
            [
                _ticket(100, {"origin": "o", "reason": "real_gap"}),  # newest
                _ticket(101, dict(self._BENIGN)),
                _ticket(102, dict(self._BENIGN)),  # oldest → processed first
            ]
        )
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=1, max_active=5, dry_run=False)
        assert len(dq.enqueued) == 1
        assert dq.enqueued[0]["payload"]["ops_ticket_id"] == 100
        # Both benign tickets were completed (drained), not left in the queue.
        assert sorted(c[0] for c in rq.completed) == [100, 101, 102]

    def test_dry_run_does_not_drain_benign(self):
        rq = _FakeResearchQueue([_ticket(1393, dict(self._BENIGN))])
        dq = _FakeDispatchQueue()
        conv.run(queue=rq, dispatch=dq, max_convert=3, max_active=5, dry_run=True)
        assert dq.enqueued == []
        assert rq.completed == []  # mutates nothing in dry-run
