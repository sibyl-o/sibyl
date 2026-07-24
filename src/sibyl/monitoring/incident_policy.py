"""Pure policy tables for incident handling (spec §7).

These map the ~15 registered webhook event types (webhooks.ALL_EVENT_TYPES) to
recovery pairings and inhibition rules. Unmapped recovery pairs return None; the
ingress warns loudly on an unmapped RECOVERY-shaped event so gaps aren't silent.
"""

from __future__ import annotations

INCIDENT_SEVERITIES: frozenset[str] = frozenset({"critical", "warning"})

# fault event_type -> the recovery event_type that schedules its close.
RECOVERY_PAIRS: dict[str, str] = {
    "paper_daemon_down": "paper_daemon_recovered",
    "broker_connectivity": "broker_connectivity_recovered",
    "memory_pressure": "memory_pressure_recovered",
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


def recovery_for(event_type: str) -> str | None:
    return RECOVERY_PAIRS.get(event_type)


def is_recovery_event(event_type: str) -> bool:
    return event_type in _RECOVERY_TO_FAULT


def fault_for_recovery(event_type: str) -> str | None:
    return _RECOVERY_TO_FAULT.get(event_type)


def inhibited_by(event_type: str) -> frozenset[str]:
    return frozenset(_INHIBITED_BY.get(event_type, set()))
