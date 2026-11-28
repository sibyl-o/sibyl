"""Pure policy tables for incident handling (spec §7).

These map registered webhook event types to recovery pairings and inhibition
rules. Only faults with a REGISTERED recovery event are paired here; the rest
use TTL/manual close fallback. Unmapped recovery pairs return None; the ingress
warns loudly on an unmapped RECOVERY-shaped event so gaps aren't silent.
"""

from __future__ import annotations

INCIDENT_SEVERITIES: frozenset[str] = frozenset({"critical", "warning"})

# Positive allowlist: event types that MAY open an incident — genuine
# operational faults worth a tracked incident + GitHub issue. This is the
# DECLARED set of incident sources; enforcement (is_incident_event_type below)
# fails OPEN for anything not explicitly denied so a new source is never lost.
# Mirrors webhooks.ALL_EVENT_TYPES minus the NON_INCIDENT set below.
INCIDENT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "kill_switch",
        "circuit_breaker",
        "drawdown",
        "model_degradation",
        "large_trade",
        "system",
        "broker_connectivity",
        "paper_daemon_down",
        "positions_reconcile_drift",
        # The reconcile could not read every broker and found no breach
        # (scripts/positions_reconcile.py::escalation_for). A warning of its own,
        # so a broker outage is tracked without paging as ledger drift.
        "positions_reconcile_error",
        # The incident sweep's GitHub closes failed (scripts/incident_sweep.py). PG
        # closes first, so this is the only sign that GitHub has drifted from PG.
        "incident_projection_failed",
        "ledger_drift",
        "stan_convergence_failure",
        "dispatch_draft_stale",
        "memory_pressure",
        # Weekly equity price-cache seam audit (scripts/price_cache_seam_watch.py).
        # Low-volume by construction (one event per weekly run, only when a
        # ticker is flagged) and each finding needs a tracked repair, so it
        # belongs on the positive allowlist rather than riding the fail-open path.
        "price_cache_seam",
        # A flip into shadow whose write failed on consecutive rounds
        # (scripts/flip_write_watch.py, #2427): sent when a domain's streak first pages
        # and on each NEW failure, never re-sent on a quiet day; one fixed message per
        # domain, so one incident per domain.
        "flip_write_failed",
        # The single-look canary's stuck holds (RSI S3a-2a): one incident per θ, paged on
        # entry and on NEW evidence (never re-sent on a day that repeats it); a clear's
        # recovery is re-sent until the close is scheduled. One pair per lane: the shadow
        # θ, and the paper_active θ.
        "single_look_stuck",
        "single_look_paper_stuck",
        # A doctor probe paged by scripts/doctor_probe_alert.py (weather v4 R4 first).
        # One event per daily run and only on a finding or a broken check, and each
        # needs a tracked follow-up.
        "doctor_probe",
    }
)

# Registered event types that are explicitly NOT incidents. `risk_breach` is a
# routine risk-manager gate outcome fired on EVERY blocked signal every cycle
# (~1,250 events / 3 days) — the risk manager working as designed, not a fault.
# It still flows to its normal alert/webhook channel; it is just kept OUT of the
# incident system-of-record and the GitHub projection. (OPS: the 48-issue
# incident-tracker flood, 2026-07.) NOTE: SEC-scout notices are handled upstream
# — they emit as `system`/info (#1540), dropped by the severity gate — so they
# need no denylist entry here.
NON_INCIDENT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "risk_breach",
    }
)

# fault event_type -> the recovery event_type that schedules its close.
# ONLY pairings whose recovery event is a REGISTERED webhook event
# (webhooks.ALL_EVENT_TYPES) belong here — a pairing to a never-emitted event
# is dead and the incident would silently never auto-close. Today only
# `paper_daemon_recovered` is registered. `broker_connectivity` and
# `memory_pressure` have NO recovery event yet, so they rely on the TTL/manual
# close fallback (spec §7.6); add a producer recovery event + a pairing here in P1.
RECOVERY_PAIRS: dict[str, str] = {
    "paper_daemon_down": "paper_daemon_recovered",
    # FULL CLEAR per domain: flip_write_watch fires the recovery only when that
    # domain's streak is 0 AND its latest attempt is a PASS newer than the paged
    # failures, never per θ; it stays pending until the store shows the close scheduled.
    "flip_write_failed": "flip_write_recovered",
    # Sent by the canary on each run whose weather shadow lane is not stuck while the
    # incident is active and its close not yet scheduled (retried until it is). The FREEZE
    # keeps at most one weather shadow θ, so that is the lane's FULL clear.
    "single_look_stuck": "single_look_unstuck",
    # The same for the paper_active lane (at most one paper_active θ per domain).
    "single_look_paper_stuck": "single_look_paper_unstuck",
    # FULL CLEAR: scripts/incident_sweep.py sends the recovery only on a sweep that
    # attempted at least one GitHub close and saw none fail. One fault, no domain.
    "incident_projection_failed": "incident_projection_recovered",
}

# Reverse: recovery event_type -> the fault it resolves.
_RECOVERY_TO_FAULT: dict[str, str] = {v: k for k, v in RECOVERY_PAIRS.items()}

# A fault -> the downstream event_types it inhibits (they're consequences).
INHIBITS: dict[str, frozenset[str]] = {
    "kill_switch": frozenset({"risk_breach", "drawdown"}),
}

_INHIBITED_BY: dict[str, set[str]] = {}
for _fault, _downstream in INHIBITS.items():
    for _d in _downstream:
        _INHIBITED_BY.setdefault(_d, set()).add(_fault)


def is_actionable(severity: str) -> bool:
    return severity in INCIDENT_SEVERITIES


def is_incident_event_type(event_type: str) -> bool:
    """Whether an actionable alert of this type may open an incident.

    Explicit noise types (NON_INCIDENT_EVENT_TYPES) are always False. Everything
    else — allowlisted types AND unknown/free-text types (e.g. an AlertManager
    alert whose event_type defaults to its title) — returns True: we fail OPEN so
    a genuinely-new incident source is never silently dropped. The ingress logs
    when a passing type is not on the positive allowlist so the gap is visible.
    """
    return event_type not in NON_INCIDENT_EVENT_TYPES


def is_known_incident_type(event_type: str) -> bool:
    """True iff event_type is on the positive INCIDENT_EVENT_TYPES allowlist."""
    return event_type in INCIDENT_EVENT_TYPES


def recovery_for(event_type: str) -> str | None:
    return RECOVERY_PAIRS.get(event_type)


def is_recovery_event(event_type: str) -> bool:
    return event_type in _RECOVERY_TO_FAULT


def fault_for_recovery(event_type: str) -> str | None:
    return _RECOVERY_TO_FAULT.get(event_type)


def inhibited_by(event_type: str) -> frozenset[str]:
    return frozenset(_INHIBITED_BY.get(event_type, set()))
