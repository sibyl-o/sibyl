"""P0 shadow-soak replay harness (no DB, no GitHub).

Feeds synthetic alert streams through IncidentIngress backed by an in-memory
FakeIncidentStore that emulates the partial-unique-index semantics, and reports
whether the run meets the spec's P0 exit criteria:
  500-event storm -> <=5 issues, <=2 transitions/signature/hr, zero double-creates.

Coverage inventory documents which alert emit sites reach ingress. The AlertManager
path validates dedup and inhibition behavior via explicit event_type metadata on
convenience methods (alert_kill_switch, alert_drawdown_warning, alert_risk_breach);
the WebhookNotifier stack is auto-wired via from_env. Canonicalization aligns the
policy vocabulary for inhibition/recovery gates (keyed on active_incident(event_type, domain)),
making those gates reachable across both stacks. Free-title AlertManager callers remain
title-keyed (distinct incidents within the stack).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_store import IncidentUpsert

# KEEP IN SYNC: mirrors BOTH rank CASE expressions in
# incident_store.py::IncidentStore.record (the pending_escalation CASE and
# the last_escalated_at CASE right below it) -- info=0, warning=1, critical=2.
# The real store's ON CONFLICT ratchets severity to the max rank ever seen and
# marks `pending_escalation` (sticky, OR'd) exactly when a recurrence's rank
# beats the row's prior rank. The fake must reproduce this so the harness can
# actually exercise the P1c.1 transition gate, not just the always-open path.
# A change to any one of these three copies without the other two silently
# desyncs the harness's simulated escalation ratchet from the real store's.
_SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}


class FakeIncidentStore:
    """In-memory emulation of the incidents table's active-uniqueness contract.

    Also emulates ``claim_projection_slot`` (durable per-incident coalesce)
    and the severity-escalation ratchet (``pending_escalation``/
    ``last_escalated_at``/monotonic ``severity``, matching
    ``IncidentUpsert``'s real fields and ``IncidentStore.record``'s rank
    semantics) -- keyed off an injected clock so the harness can simulate the
    rate-limit window without wall-clock sleeps.
    """

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self._by_sig: dict[str, dict[str, Any]] = {}  # active incidents
        self._next_id = 1
        self._clock = clock or (lambda: 0.0)
        self._last_projected: dict[int, float] = {}  # incident_id -> last claim time

    def record(
        self,
        *,
        signature_hash: str,
        signature_debug: str,
        event_type: str,
        domain: str | None,
        entity: str | None,
        severity: str,
        payload: dict[str, Any],
    ) -> IncidentUpsert:
        row = self._by_sig.get(signature_hash)
        if row is None:
            row = {
                "id": self._next_id,
                "event_type": event_type,
                "domain": domain,
                "count": 1,
                "pending_close": False,
                "severity": severity,
                "pending_escalation": False,
                "last_escalated_at": None,
            }
            self._by_sig[signature_hash] = row
            self._next_id += 1
            self._last_projected[row["id"]] = self._clock()
            return IncidentUpsert(
                id=row["id"],
                occurrence_count=1,
                inserted=True,
                pending_escalation=False,
                last_escalated_at=None,
                severity=severity,
            )
        row["count"] += 1
        row["pending_close"] = False  # a new fault cancels a scheduled close
        escalated = _SEVERITY_RANK[severity] > _SEVERITY_RANK[row["severity"]]
        if escalated:
            row["severity"] = severity
            row["last_escalated_at"] = self._clock()
        row["pending_escalation"] = row["pending_escalation"] or escalated
        return IncidentUpsert(
            id=row["id"],
            occurrence_count=row["count"],
            inserted=False,
            pending_escalation=row["pending_escalation"],
            last_escalated_at=row["last_escalated_at"],
            severity=row["severity"],
        )

    def clear_pending_escalation(self, incident_id: int, as_of: float | None) -> bool:
        """CAS-clear, mirroring ``IncidentStore.clear_pending_escalation``: only
        clears when the row is still pending AND ``last_escalated_at`` hasn't
        moved since the projection that's clearing it started (an escalation
        landing in between must survive)."""
        for r in self._by_sig.values():
            if (
                r["id"] == incident_id
                and r["pending_escalation"]
                and r["last_escalated_at"] == as_of
            ):
                r["pending_escalation"] = False
                return True
        return False

    def claim_projection_slot(self, incident_id: int, window_seconds: float) -> bool:
        """Emulates the store's atomic UPDATE ... WHERE last_projected_at < now() - window."""
        last = self._last_projected.get(incident_id, float("-inf"))
        if self._clock() - last >= window_seconds:
            self._last_projected[incident_id] = self._clock()
            return True
        return False

    def active_incident(self, event_type: str, domain: str | None) -> int | None:
        matching = [
            r
            for r in self._by_sig.values()
            if r["event_type"] == event_type and r["domain"] == domain
        ]
        if not matching:
            return None
        return int(max(matching, key=lambda r: r["id"])["id"])

    def schedule_close(self, incident_id: int) -> bool:
        for r in self._by_sig.values():
            if r["id"] == incident_id:
                r["pending_close"] = True
                return True
        return False

    def due_closes(self, stability_seconds: int) -> list[int]:
        return [r["id"] for r in self._by_sig.values() if r["pending_close"]]

    def close(self, incident_id: int, *, close_reason: str) -> bool:
        for sig, r in list(self._by_sig.items()):
            if r["id"] == incident_id:
                del self._by_sig[sig]
                return True
        return False


class _CountingProjector:
    def __init__(self) -> None:
        self.opens = 0
        self.recurrences = 0
        self.per_sig: dict[str, int] = {}
        self.opens_per_sig: dict[str, int] = {}

    def project(self, action: dict[str, Any]) -> None:
        act = action.get("action")
        sig = action.get("signature", str(action.get("incident_id")))
        if act == "open":
            self.opens += 1
            self.opens_per_sig[sig] = self.opens_per_sig.get(sig, 0) + 1
        elif act == "recurrence":
            self.recurrences += 1
        if act in ("open", "recurrence"):
            self.per_sig[sig] = self.per_sig.get(sig, 0) + 1


@dataclass
class StormReport:
    opens: int
    recurrences: int
    transitions_per_sig: dict[str, int] = field(default_factory=dict)
    double_creates: int = 0


def run_storm(events: list[dict], *, rate_limit_seconds: float) -> StormReport:
    t = {"v": 0.0}
    store = FakeIncidentStore(clock=lambda: t["v"])
    projector = _CountingProjector()
    ingress = IncidentIngress(store, projector, rate_limit_seconds=rate_limit_seconds)
    for i, ev in enumerate(events):
        t["v"] = float(i)  # 1 simulated second between events
        ingress.handle(
            event_type=ev["event_type"],
            message=ev["message"],
            severity=ev["severity"],
            domain=ev.get("domain"),
            entity=ev.get("entity"),
            details=ev.get("details", {}),
        )
    # A double-create is a signature that received MORE THAN ONE "open". The
    # partial unique index makes that impossible in the real store; the harness
    # asserts the ingress never even requests it.
    double_creates = sum(1 for v in projector.opens_per_sig.values() if v > 1)
    return StormReport(
        opens=projector.opens,
        recurrences=projector.recurrences,
        transitions_per_sig=dict(projector.per_sig),
        double_creates=double_creates,
    )


# Coverage inventory: which alert emit sites reach ingress. Grep-derived list
# from the P0 wiring (webhook stack per-caller in P1; AlertManager wired in P0).
_EMIT_SITES = [
    {
        "stack": "AlertManager",
        "site": "cli/factory.py:3012",
        "reaches_ingress": True,
        "note": (
            "Validates dedup and inhibition: the 3 convenience methods "
            "alert_kill_switch, alert_drawdown_warning, alert_risk_breach stamp "
            "explicit event_type, aligning the policy vocabulary (inhibition/recovery "
            "gates key on active_incident(event_type, domain)) and making those gates "
            "reachable across both stacks. WebhookNotifier stack is auto-wired via "
            "from_env. Free-title AlertManager callers without a convenience-method "
            "equivalent remain title-keyed for dedup (distinct incidents within the stack)."
        ),
    },
    {
        "stack": "WebhookNotifier",
        "site": "from_env() (~34 call sites)",
        "reaches_ingress": False,
        "note": "P1: thread incident_hook (~34 sites across ~22 files)",
    },
]


def coverage_inventory() -> list[dict]:
    return list(_EMIT_SITES)


# The three failed-unit SETS the unit-liveness storm cycles through. Each event
# rotates the order and varies the leading finding-count so PRE-FIX (message
# embeds the raw per-contract slug / raw enumeration) every event forks a new
# signature, but POST-FIX (event-type allowlist drops risk_breach; the signature
# canonicalizes the contract slug and the failed-unit set) the whole storm
# collapses to one incident per distinct SET.
_STORM_UNIT_SETS = [
    ["sibyl-db-backup.service", "sibyl-daily-digest.service"],
    ["sibyl-anomaly-triage.service"],
    ["sibyl-db-backup.service", "sibyl-daily-digest.service", "sibyl-ownership-sweep.service"],
]

# ALPHABETIC per-contract matchup codes (like the real Kalshi tickers
# `kxmlbgame25jul27ladnym-lad`): the number rule can't strip these, so PRE-FIX
# each forks a new signature — exactly the per-contract fan-out. Post-fix the
# whole `kx…` ticker collapses to `<contract>` (and risk_breach is dropped).
_STORM_TEAMS = ["ladnym", "bosnyy", "chikc", "seatex", "atlmil", "sdgphi"]


def storm_events(n: int) -> list[dict]:
    """A realistic production storm (OPS 2026-07). Three interleaved streams:

    1. routine risk-gate rejections, a UNIQUE Kalshi contract per event — the
       29-issue liquidity/correlation/bracket/position flood;
    2. unit-liveness alerts whose failed-unit enumeration changes order/length
       every run — the 10-issue growing-tail flood;
    3. a genuine recurring ledger_drift signal with volatile magnitudes.

    Pre-fix this fans out to O(n) issues; post-fix it must collapse to <=5
    (stream 1 dropped by the allowlist, stream 2 -> one per distinct SET,
    stream 3 -> one).
    """
    events: list[dict] = []
    for i in range(n):
        bucket = i % 3
        j = i // 3  # iteration WITHIN this stream (so each stream varies fully)
        if bucket == 0:
            team = _STORM_TEAMS[j % len(_STORM_TEAMS)]
            ticker = f"kxmlbgame25jul{j % 28 + 1}{team}-{team[:3]}"
            events.append(
                {
                    "event_type": "risk_breach",
                    "domain": None,
                    "entity": None,
                    "message": (
                        f"liquidity block: spread_too_wide ({j % 20} > {j % 10}) "
                        f"(contract: {ticker})"
                    ),
                    "severity": "warning",
                    "details": {},
                }
            )
        elif bucket == 1:
            base = _STORM_UNIT_SETS[j % len(_STORM_UNIT_SETS)]  # cycle all 3 sets
            k = j % len(base)
            rotated = base[k:] + base[:k]  # deterministic per-j rotation
            enum = " ".join(f"user-scope unit {u} is in failed state" for u in rotated)
            events.append(
                {
                    "event_type": "system",
                    "domain": None,
                    "entity": None,
                    "message": f"unit liveness: {len(rotated) + j % 3} critical finding(s) {enum}",
                    "severity": "critical",
                    "details": {},
                }
            )
        else:
            events.append(
                {
                    "event_type": "ledger_drift",
                    "domain": "crypto",
                    "entity": "kraken",
                    "message": f"shadow fold mismatch: dcash={i}c dreal={i * 2}c",
                    "severity": "warning",
                    "details": {},
                }
            )
    return events


if __name__ == "__main__":  # pragma: no cover
    import json as _json

    rep = run_storm(storm_events(500), rate_limit_seconds=3600.0)
    print(_json.dumps(rep.__dict__, default=str, indent=2))
    print("coverage:", _json.dumps(coverage_inventory(), indent=2))
