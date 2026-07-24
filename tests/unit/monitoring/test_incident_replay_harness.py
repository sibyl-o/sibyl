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
    # 1-hour coalesce window => each of the 5 signatures projects one "open" and
    # coalesces the other 99 fires (the storm spans ~500 simulated seconds < 1h).
    report = run_storm(_storm_events(500), rate_limit_seconds=3600.0)
    assert report.opens <= 5  # spec: <=5 issues
    assert report.double_creates == 0  # spec: zero double-creates
    # spec: <=2 transitions/signature/hour (opens + coalesced recurrences)
    assert all(v <= 2 for v in report.transitions_per_sig.values())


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
