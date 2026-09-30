"""Deliver a paging event to Slack AND to the incident system, and read back whether its
recovery was acknowledged (#2427 round 2's lessons, shared by every producer that needs
them; first user: ``autopilot/single_look_canary.py``).

Two facts make ``WebhookNotifier.notify_sync`` alone unsafe for a recovery-paired fault,
whose incident is TTL-excluded (quiet is not recovery), so a lost recovery orphans it:

- its ``True`` covers Slack, and it returns ``True`` WITHOUT calling its incident hook when
  no Slack channel applies (no webhook URL, no bot token);
- the hook's exceptions are swallowed.

So :func:`deliver` sends to Slack with the webhook stack's hook disabled and drives the
incident ingress itself (an error there propagates to the caller), and
:func:`acknowledged` reads the incident store back: a recovery is done only when no open
row of the fault is left off the close path.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _no_hook(*_: Any, **__: Any) -> None:
    """The webhook stack's incident hook, disabled: :func:`deliver` drives the ingress."""


def deliver(event_type: str, message: str, details: dict[str, Any], severity: str) -> bool:
    """Send one event to Slack and to the incident ingress. True only when both took it
    (incidents disabled counts as taken). Raises when the ingress raises: the caller
    decides (a producer that must not stop logs it and treats it as not delivered)."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import _extract_entity
    from sibyl.monitoring.webhooks import WebhookNotifier

    slack = WebhookNotifier.from_env(incident_hook=_no_hook).notify_sync(
        event_type, message, details, severity=severity
    )
    if incident_hook.incidents_enabled():
        ingress = incident_hook.get_ingress()
        if ingress is None:
            logger.warning("incident delivery: incidents are enabled but unreachable")
            return False
        ingress.handle(
            event_type=event_type,
            message=message,
            severity=severity,
            domain=details.get("domain"),
            entity=_extract_entity(details),
            details=details,
        )
    return bool(slack)


def acknowledged(fault_event_type: str, domain: str | None) -> bool | None:
    """Whether the incident side holds nothing unresolved for ``fault_event_type`` in
    ``domain``: True (incidents disabled, or every open row's close is scheduled), False
    (an open row is not on the close path), None (enabled, but unobservable)."""
    from sibyl.monitoring import incident_hook

    if not incident_hook.incidents_enabled():
        return True
    ingress = incident_hook.get_ingress()
    if ingress is None:
        return None
    return not ingress.store.unacknowledged_incidents(fault_event_type, domain)
