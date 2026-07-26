"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (-> no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy AND a
bounded PG reachability probe succeeds (see ``_pg_reachable``).

``get_ingress()`` is the production entrypoint: a process-singleton built
once (flag-gated + PG-probed) and cached for the life of the process, so the
webhook stack (``webhooks.WebhookNotifier.from_env``) and the alert stack
(``cli.factory``) share exactly one ``IncidentIngress`` instance.
``build_ingress()`` remains the un-cached builder — callers that want a
fresh instance (or the singleton internals) still use it.

P1b selects the projector: ``GitHubProjector`` when ``SIBYL_INCIDENTS_GITHUB``
is truthy AND a GH token is configured (``SIBYL_INCIDENTS_GH_TOKEN``);
otherwise (including any selection error) it falls back to ``DryRunProjector``,
which logs the action and writes nothing to GitHub.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")


def _pg_reachable(timeout_s: int = 3) -> bool:
    """Bounded PG connectivity probe.

    Opens (and immediately closes) a real connection with a short
    ``connect_timeout`` so a down/unreachable PG degrades ``get_ingress()``
    to no-op wiring instead of adding latency to the alert-dispatch path the
    first time an incident-severity alert fires.
    """
    try:
        import psycopg2

        from sibyl.db import SibylDatabaseConfig, connect_host

        cfg = SibylDatabaseConfig.from_env()
        conn = psycopg2.connect(
            host=connect_host(cfg.host),
            port=cfg.port,
            dbname=cfg.dbname,
            user=cfg.user,
            password=cfg.password,
            connect_timeout=timeout_s,
        )
        conn.close()
        return True
    except Exception:  # noqa: BLE001 — incidents must never break startup
        logger.warning("incident: PG unreachable, disabling incident wiring", exc_info=True)
        return False


def _select_projector(store):
    """Pick the projector: GitHubProjector when SIBYL_INCIDENTS_GITHUB is truthy
    AND a GH token is configured; otherwise DryRunProjector. Any error → dry-run
    (fail-soft — a projector-selection failure must never break wiring)."""
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    if not _truthy("SIBYL_INCIDENTS_GITHUB"):
        return DryRunProjector()
    try:
        from sibyl.monitoring.incident_github import GitHubClient
        from sibyl.monitoring.incident_projector_github import GitHubProjector

        client = GitHubClient.from_env()
        if client is None:
            logger.warning(
                "SIBYL_INCIDENTS_GITHUB is on but no GH token "
                "(SIBYL_INCIDENTS_GH_TOKEN unset); falling back to dry-run projection"
            )
            return DryRunProjector()
        return GitHubProjector(client, store)
    except Exception:  # noqa: BLE001 — projector selection must never break wiring
        logger.warning("GitHub projector unavailable; falling back to dry-run", exc_info=True)
        return DryRunProjector()


def build_ingress():  # -> IncidentIngress | None
    if not _truthy("SIBYL_INCIDENTS_ENABLED"):
        return None
    if not _pg_reachable():
        return None
    try:
        from sibyl.monitoring.incident_ingress import IncidentIngress
        from sibyl.monitoring.incident_store import IncidentStore

        store = IncidentStore()
        return IncidentIngress(store, _select_projector(store))
    except Exception:  # noqa: BLE001 — incidents must never break startup
        logger.warning("incident ingress unavailable; incidents disabled", exc_info=True)
        return None


_INGRESS_LOCK = threading.Lock()
_INGRESS: object | None = None
_BUILT = False


def get_ingress():  # -> IncidentIngress | None
    """Process-singleton ingress (built once, flag-gated + PG-probed)."""
    global _INGRESS, _BUILT  # noqa: PLW0603
    if _BUILT:  # fast path, no lock
        return _INGRESS
    with _INGRESS_LOCK:
        if not _BUILT:  # double-checked
            _INGRESS = build_ingress()
            _BUILT = True
    return _INGRESS


def reset_ingress() -> None:
    """Test-only: drop the cached singleton so the next ``get_ingress()`` rebuilds."""
    global _INGRESS, _BUILT  # noqa: PLW0603
    with _INGRESS_LOCK:
        _INGRESS = None
        _BUILT = False
