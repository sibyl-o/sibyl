"""IncidentIngress — the single consumption point for BOTH alert stacks.

Normalizes an alert into a signature, applies policy (actionable? recovery?
inhibited?), drives the IncidentStore, and hands the resulting transition to a
dry-run projector. A per-signature rate limiter coalesces storms. Every public
entry point is fail-soft: the alert path must never break.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.monitoring import incident_policy as policy
from sibyl.monitoring.incident_signature import compute_signature

logger = logging.getLogger(__name__)


def extract_entity(details: dict[str, Any]) -> str | None:
    """Pull the scoping entity from an alert's details (broker/account/model/symbol): the
    entity the ingress signs an incident with (a producer that drives the ingress itself
    passes the same one)."""
    for key in ("entity", "broker", "account", "account_id", "model", "symbol", "ticker"):
        val = details.get(key)
        if val:
            return str(val)
    return None


_extract_entity = extract_entity  # the historical private name


class IncidentIngress:
    def __init__(
        self,
        store: Any,
        projector: Any,
        *,
        rate_limit_seconds: float = 3600.0,
    ) -> None:
        self._store = store
        self._projector = projector
        self._rate_limit_s = rate_limit_seconds

    @property
    def store(self) -> Any:
        """The incident store this ingress writes (read by a producer that must confirm
        its recovery was acknowledged, e.g. ``scripts/flip_write_watch.py``)."""
        return self._store

    # -- Adapters for the two stacks' native hook shapes --------------------

    def webhook_hook(self, event_type: str, message: str, severity: str, details: dict) -> None:
        try:
            details = details or {}
            self.handle(
                event_type=event_type,
                message=message,
                severity=severity,
                domain=details.get("domain"),
                entity=_extract_entity(details),
                details=details,
            )
        except Exception:  # noqa: BLE001 — alert path is sacrosanct
            logger.warning("incident webhook_hook raised", exc_info=True)

    def alert_hook(self, level: str, title: str, message: str, metadata: dict) -> None:
        try:
            details = metadata or {}
            self.handle(
                event_type=details.get("event_type", title),
                message=message,
                severity=level,  # AlertLevel.value: info/warning/error/critical
                domain=details.get("domain"),
                entity=_extract_entity(details),
                details=details,
            )
        except Exception:  # noqa: BLE001
            logger.warning("incident alert_hook raised", exc_info=True)

    # -- Core ---------------------------------------------------------------

    def handle(
        self,
        *,
        event_type: str,
        message: str,
        severity: str,
        domain: str | None,
        entity: str | None,
        details: dict[str, Any],
    ) -> None:
        # AlertManager uses 'error' — fold it into 'critical' for our vocabulary.
        if severity == "error":
            severity = "critical"

        # 1. Recovery events schedule a close on their paired fault's active incident.
        if policy.is_recovery_event(event_type):
            fault = policy.fault_for_recovery(event_type)
            # ALL active rows of the fault, not LIMIT-1: pre-canonicalization
            # volatile signatures could fork several open rows for one fault,
            # and closing only the newest orphaned the rest forever (id 3501).
            # INVARIANT (panel 2026-07-30): a recovery event must mean "this
            # fault type is FULLY clear in this domain" — its producer fires
            # only on a transition to all-healthy. A partial/per-entity
            # recovery must NOT register in RECOVERY_PAIRS (it would close
            # still-live siblings); it needs a signature-targeted close
            # instead. Pinned by test_recovery_pairs_are_full_clear_semantics.
            actives = self._store.active_incidents(fault, domain) if fault else []
            for active in actives:
                if self._store.schedule_close(active):
                    self._project({"action": "schedule_close", "incident_id": active})
            return

        # 2. Only critical/warning become incidents.
        if not policy.is_actionable(severity):
            return

        # 2b. Event-type allowlist. Routine high-volume gate outcomes
        # (risk_breach — the risk manager blocking a trade every cycle) and
        # research notices (sec_scout) are NOT incidents: they still went to
        # their normal alert channel, but must not enter the incident SoR or the
        # GitHub projection (OPS: the 48-issue tracker flood, 2026-07). Fail OPEN
        # for unknown types so a genuinely-new incident source is never silently
        # dropped, but log the unrecognized type so it can be triaged into the
        # policy allowlist.
        if not policy.is_incident_event_type(event_type):
            logger.info(
                "incident ingress dropped non-incident event_type=%s (sev=%s)",
                event_type,
                severity,
            )
            return
        if not policy.is_known_incident_type(event_type):
            logger.warning(
                "incident ingress: unrecognized event_type=%s projected "
                "(not on INCIDENT_EVENT_TYPES); add it to incident_policy to make it explicit",
                event_type,
            )

        # 3. Inhibition: a consequence event with an active inhibitor is recorded nowhere.
        for inhibitor in policy.inhibited_by(event_type):
            if self._store.active_incident(inhibitor, domain) is not None:
                logger.info("incident %s inhibited by active %s", event_type, inhibitor)
                return

        # 4. Upsert-or-bump.
        sig_hash, sig_debug = compute_signature(event_type, domain, entity, message)
        res = self._store.record(
            signature_hash=sig_hash,
            signature_debug=sig_debug,
            event_type=event_type,
            domain=domain,
            entity=entity,
            severity=severity,
            payload={"message": message, "details": details},
        )

        # 5. Transition-gated projection (P1c.1): a NEW incident always projects;
        #    a recurrence projects ONLY when it carries a pending severity
        #    escalation AND wins the durable flap-guard slot. Plain recurrences
        #    are silent — occurrence_count still bumped, GitHub/Slack untouched.
        #    The slot claim is load-bearing for race safety (two concurrent
        #    escalation detections admit one projector run per window).
        if res.inserted:
            self._project(
                {
                    "action": "open",
                    "incident_id": res.id,
                    "inserted": True,
                    "signature": sig_debug,
                    "occurrence_count": res.occurrence_count,
                }
            )
        elif res.pending_escalation and self._store.claim_projection_slot(
            res.id, self._rate_limit_s
        ):
            ok = self._project(
                {
                    "action": "recurrence",
                    "transition": "severity_escalated",
                    "severity": res.severity,
                    "incident_id": res.id,
                    "inserted": False,
                    "signature": sig_debug,
                    "occurrence_count": res.occurrence_count,
                }
            )
            # `last_escalated_at is not None` guards a future drift bug: it
            # cannot legitimately be NULL when pending_escalation is True, but
            # a NULL anchor would make the CAS's `IS NOT DISTINCT FROM NULL`
            # match ANY NULL row instead of refusing — so require a real
            # anchor value rather than trust the invariant blindly.
            if ok and res.last_escalated_at is not None:
                # CAS on the escalation timestamp: an escalation landing after
                # the projector succeeded re-stamps it and survives this clear.
                self._store.clear_pending_escalation(res.id, res.last_escalated_at)

    def _project(self, action: dict[str, Any]) -> bool:
        """Returns True iff projection fully succeeded (None → True: bare
        projectors and DryRun return None on success)."""
        try:
            result = self._projector.project(action)
        except Exception:  # noqa: BLE001 — projector must never break ingress
            logger.warning("incident projector raised", exc_info=True)
            return False
        return True if result is None else bool(result)
