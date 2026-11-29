"""Deliver a paging event to Slack AND to the incident system, and read the incident store
as the truth of what was paged (#2427's lessons, shared by every producer that needs
them; first user: ``autopilot/single_look_canary.py``).

Two facts make ``WebhookNotifier.notify_sync`` alone unsafe for a recovery-paired fault,
whose incident is TTL-excluded (quiet is not recovery), so a lost recovery orphans it:

- its ``True`` covers Slack, and it returns ``True`` WITHOUT calling its incident hook when
  no Slack channel applies (no webhook URL, no bot token);
- the hook's exceptions are swallowed.

So :func:`deliver` sends to Slack with the webhook stack's hook disabled and drives the
incident ingress itself, reporting each side (:class:`Delivery`). Its two halves are public
for a producer whose page and record differ (``scripts/unit_liveness_sweeper.py``: a standing
failure is RECORDED at its finding severity on every sweep, and only REMINDED in Slack, at
warning, now and then): :func:`notifier_without_incident_hook` for the Slack side and
:func:`record_incident` for the ingress side. And a producer decides
from :func:`latest_incident`, never from a local memory of what it sent (#2427 round 3:
the incident store is the truth): whether the fault's latest incident is active, whether
its close is scheduled, how it closed, and what it was last paged for.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Delivery:
    """What one send reached: Slack, and the incident ingress. Neither says the incident
    is on its close path: re-read :func:`latest_incident` for that."""

    slack: bool
    incident: bool


class IncidentTruthUnavailable(RuntimeError):
    """The incident store cannot be read: incidents disabled, or enabled but unreachable."""


class IncidentsDisabled(IncidentTruthUnavailable):
    """Incidents are disabled: no incident exists to read (a known state, unlike an
    unreachable store, which may hold one)."""


def _no_hook(*_: Any, **__: Any) -> None:
    """The webhook stack's incident hook, disabled: :func:`deliver` drives the ingress."""


def notifier_without_incident_hook() -> Any:
    """A ``WebhookNotifier`` from the environment whose incident hook is disabled: what it
    sends reaches Slack only, and the caller records the incident itself. (``from_env``
    otherwise attaches the ingress, which would record the event at the SEND severity.)"""
    from sibyl.monitoring.webhooks import WebhookNotifier

    return WebhookNotifier.from_env(incident_hook=_no_hook)


def record_incident(event_type: str, message: str, details: dict[str, Any], severity: str) -> bool:
    """Drive the incident ingress with one event, nothing else. False when incidents are
    disabled or unreachable, or the ingress raised (logged at WARNING)."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import extract_entity

    if not incident_hook.incidents_enabled():
        return False
    ingress = incident_hook.get_ingress()
    if ingress is None:
        logger.warning("incident delivery: incidents are enabled but unreachable")
        return False
    try:
        ingress.handle(
            event_type=event_type,
            message=message,
            severity=severity,
            domain=details.get("domain"),
            entity=extract_entity(details),
            details=details,
        )
    except Exception:  # noqa: BLE001 — reported as not reached; the store decides again
        logger.warning("incident delivery: the ingress raised on %s", event_type, exc_info=True)
        return False
    return True


def deliver(event_type: str, message: str, details: dict[str, Any], severity: str) -> Delivery:
    """Send one event to Slack and to the incident ingress. ``incident`` is False when
    incidents are disabled or unreachable, or the ingress raised (logged at WARNING); a
    Slack error propagates."""
    slack = notifier_without_incident_hook().notify_sync(
        event_type, message, details, severity=severity
    )
    incident = record_incident(event_type, message, details, severity)
    return Delivery(slack=bool(slack), incident=incident)


def latest_incident(event_type: str, domain: str) -> dict[str, Any] | None:
    """``domain``'s latest ``event_type`` incident in any state
    (``IncidentStore.latest_incidents``), or None when it has none. Raises
    :class:`IncidentsDisabled` when incidents are disabled,
    :class:`IncidentTruthUnavailable` when they are enabled but unreachable, and whatever
    the store raises on a failed read: an unreadable truth is never "none"."""
    from sibyl.monitoring import incident_hook

    if not incident_hook.incidents_enabled():
        raise IncidentsDisabled("incidents are disabled")
    ingress = incident_hook.get_ingress()
    if ingress is None:
        raise IncidentTruthUnavailable("incidents are enabled but unreachable")
    rows = [r for r in ingress.store.latest_incidents(event_type) if r["domain"] == domain]
    return rows[0] if rows else None
