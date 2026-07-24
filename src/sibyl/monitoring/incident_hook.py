"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (→ no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy and PG is
reachable. P0 runs in dry-run mode: the projector logs but writes nothing to
GitHub.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")


def build_ingress():  # -> IncidentIngress | None
    if not _truthy("SIBYL_INCIDENTS_ENABLED"):
        return None
    try:
        from sibyl.monitoring.incident_ingress import IncidentIngress
        from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
        from sibyl.monitoring.incident_store import IncidentStore

        return IncidentIngress(IncidentStore(), DryRunProjector())
    except Exception:  # noqa: BLE001 — incidents must never break startup
        logger.warning("incident ingress unavailable; incidents disabled", exc_info=True)
        return None
