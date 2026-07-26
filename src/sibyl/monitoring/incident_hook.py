"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (-> no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy.

NOTE: this does NOT verify PG connectivity. SibylDatabase builds its pool
lazily, so a genuinely-down PG is only discovered on the FIRST alert dispatch
(swallowed fail-soft, but it pays a synchronous connect-timeout on the
alert-path tail, e.g. inside AlertManager.alert()).
P1 TODO before flipping SIBYL_INCIDENTS_ENABLED=1 in prod: add an explicit
short-timeout PG ping here and return None if it fails, so a down PG degrades
to no-op wiring instead of adding latency to the alert path.

P0 runs dry-run: the projector logs but writes nothing to GitHub.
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
