"""P0 exit gate: a 500-event storm must collapse to a handful of issues."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

# `scripts/` is not an importable package under the full pytest suite (it has
# no `__init__.py` and isn't on sys.path), so a direct
# `from scripts.incident_replay_harness import ...` raises
# `ModuleNotFoundError: No module named 'scripts'`. Load the module by file
# path instead -- mirrors the convention in
# `tests/unit/scripts/test_alpha_decay_watcher.py`.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "incident_replay_harness.py"

_spec = importlib.util.spec_from_file_location("incident_replay_harness", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
_harness = importlib.util.module_from_spec(_spec)
sys.modules["incident_replay_harness"] = _harness
_spec.loader.exec_module(_harness)

from sibyl.monitoring.incident_ingress import IncidentIngress  # noqa: E402

FakeIncidentStore = _harness.FakeIncidentStore
run_storm = _harness.run_storm


def _storm_events(n: int) -> list[dict]:
    # 5 distinct signatures, each fired n/5 times (a classic flapping storm).
    sigs = [
        ("ledger_drift", "crypto", "kraken", "drift"),
        ("positions_reconcile_drift", "crypto", "alpaca", "reconcile"),
        ("broker_connectivity", "futures", "ibkr", "down"),
        ("memory_pressure", None, "host", "mem 91%"),
        ("stan_convergence_failure", "economics", "model", "no converge"),
    ]
    events = []
    for i in range(n):
        et, dom, ent, msg = sigs[i % len(sigs)]
        events.append(
            {
                "event_type": et,
                "domain": dom,
                "entity": ent,
                "message": f"{msg} {i}",
                "severity": "critical",
                "details": {},
            }
        )
    return events


def test_500_event_storm_collapses_to_five_issues():
    # Each of the 5 signatures projects exactly one "open"; the other 99 fires
    # per signature are uniform "critical" -- no severity escalation ever
    # occurs, so P1c.1's transition gate (incident_ingress.py's `res.
    # pending_escalation and self._store.claim_projection_slot(...)` check)
    # never even attempts a recurrence projection. This is NOT the 1-hour
    # rate-limit window coalescing anything (that machinery is exercised by
    # test_escalation_storm_projects_exactly_once_then_stays_silent below,
    # where a real escalation exists to coalesce) -- plain recurrences are
    # silent by design regardless of the window, so recurrences == 0 here is
    # pinned explicitly, not just bounded via transitions_per_sig.
    report = run_storm(_storm_events(500), rate_limit_seconds=3600.0)
    assert report.opens <= 5  # spec: <=5 issues
    assert report.recurrences == 0  # silent by design: uniform storm never escalates
    assert report.double_creates == 0  # spec: zero double-creates
    # spec: <=2 transitions/signature/hour (opens + any escalation projections)
    assert all(v <= 2 for v in report.transitions_per_sig.values())


def test_escalation_storm_projects_exactly_once_then_stays_silent():
    """Finding A coverage: exercise the P1c.1 transition gate for real.

    A signature opens at "warning"; then, once the rate-limit window has
    elapsed, fires 20 "critical" recurrences. Severity ratchets
    warning->critical on the FIRST critical recurrence (the only rank
    increase in the whole stream) -- that one carries `pending_escalation`
    and wins the projection-slot claim (the open itself already stamped
    `last_projected_at`, so the window must elapse before ANY recurrence,
    escalating or not, can claim the slot -- mirrors `IncidentStore.record`'s
    `last_projected_at=now()` on insert). The remaining 19 are already at top
    rank (no further escalation possible) and stay silent regardless of the
    slot. On the one successful projection the sticky marker must CAS-clear
    -- this is what makes the *next* escalation (if any) projectable rather
    than permanently suppressed.
    """
    t = {"v": 0.0}
    store = FakeIncidentStore(clock=lambda: t["v"])
    projector = _harness._CountingProjector()
    ingress = IncidentIngress(store, projector, rate_limit_seconds=5.0)

    def fire(ts: float, severity: str) -> None:
        t["v"] = ts
        ingress.handle(
            event_type="risk_breach",
            message=f"m{ts}",
            severity=severity,
            domain="crypto",
            entity="kraken",
            details={},
        )

    fire(0.0, "warning")
    for i in range(20):
        fire(10.0 + i, "critical")  # first arrives well past the 5s window

    assert projector.opens == 1
    assert projector.recurrences == 1  # exactly one escalation projection, not 20

    incident_id = store.active_incident("risk_breach", "crypto")
    assert incident_id is not None
    row = next(r for r in store._by_sig.values() if r["id"] == incident_id)
    assert row["severity"] == "critical"  # ratcheted, monotonic
    assert row["pending_escalation"] is False  # cleared after the successful projection


def test_fake_store_enforces_single_open_per_signature():
    store = FakeIncidentStore()
    a = store.record(
        signature_hash="s",
        signature_debug="d",
        event_type="x",
        domain="d",
        entity="e",
        severity="critical",
        payload={},
    )
    b = store.record(
        signature_hash="s",
        signature_debug="d",
        event_type="x",
        domain="d",
        entity="e",
        severity="critical",
        payload={},
    )
    assert a.inserted is True and b.inserted is False  # partial-index behavior
    assert a.id == b.id


def test_fake_store_active_incident_returns_most_recent():
    store = FakeIncidentStore()
    a = store.record(
        signature_hash="s1",
        signature_debug="d",
        event_type="risk_breach",
        domain="crypto",
        entity="e1",
        severity="critical",
        payload={},
    )
    b = store.record(
        signature_hash="s2",
        signature_debug="d",
        event_type="risk_breach",
        domain="crypto",
        entity="e2",
        severity="critical",
        payload={},
    )
    # two active incidents share (event_type, domain); most-recent (highest id) wins
    assert store.active_incident("risk_breach", "crypto") == b.id
    assert b.id > a.id
