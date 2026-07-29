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
storm_events = _harness.storm_events


def test_500_event_storm_collapses_to_five_issues():
    # OPS 2026-07: this storm models the REAL flood — per-contract risk-gate
    # rejections + a growing-tail unit-liveness enumeration + a genuine recurring
    # ledger_drift. PRE-FIX it fanned out to ~1 issue per contract / per audit
    # run (the 48-issue flood); POST-FIX the event-type allowlist (#1544) drops
    # the risk_breach stream and the signature canonicalization collapses the
    # unit-liveness enumeration to one issue per distinct failed-unit SET. The
    # earlier version of this test used 5 fixed signatures whose only per-event
    # variation was a bare integer redaction stripped — it could not exhibit the
    # production fan-out and passed against the buggy code (a vacuous gate).
    #
    # MERGE (P1c.1 × #1544): storm_events now lives in the harness module (main
    # moved it off the local `_storm_events` helper), and its three streams each
    # carry UNIFORM per-signature severity (stream 1 all-critical, stream 2
    # all-warning; stream 0 dropped by the allowlist). No rank ever increases, so
    # P1c.1's transition gate (incident_ingress.py's `res.pending_escalation and
    # self._store.claim_projection_slot(...)`) never fires — plain recurrences
    # stay silent. The `recurrences == 0` assertion below is preserved from the
    # P1c.1 side to pin that silent-by-design property explicitly (the escalation
    # path itself is covered by test_escalation_storm_...  below, where a real
    # warning→critical ratchet exists to project exactly once).
    report = run_storm(storm_events(500), rate_limit_seconds=3600.0)
    assert report.opens <= 5  # spec: <=5 issues (risk_breach dropped; sets collapse)
    assert report.recurrences == 0  # silent by design: uniform-severity storm never escalates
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

    # MERGE ADAPTATION (P1c.1 × #1544): this test drives the REAL IncidentIngress,
    # whose new step-2b allowlist (is_incident_event_type) drops `risk_breach`
    # BEFORE record() — so the original event_type would never reach the store and
    # opens would be 0. Switch to `kill_switch`, an INCIDENT_EVENT_TYPES-allowlisted
    # type, so the warning→critical escalation branch is still exercised. (kill_switch
    # is an inhibitor, not inhibited, so it also clears the step-3 inhibition gate.)
    def fire(ts: float, severity: str) -> None:
        t["v"] = ts
        ingress.handle(
            event_type="kill_switch",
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

    incident_id = store.active_incident("kill_switch", "crypto")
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
