"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (-> no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy AND a
bounded PG reachability probe succeeds (see ``_pg_reachable``).

``get_ingress()`` is the production entrypoint: a process-singleton built
once (flag-gated + PG-probed) and cached for the life of the process, so the
webhook stack (``webhooks.WebhookNotifier.from_env``) and the alert stack
(``cli.factory``) share exactly one ``IncidentIngress`` instance.
``build_ingress()`` remains the un-cached builder — callers that want a
fresh instance (or the singleton internals) still use it.

Projector selection (``_select_projector``): ``SIBYL_INCIDENTS_GITHUB`` gates
GitHub-issue projection, ``SIBYL_INCIDENTS_SLACK`` gates the P1c Slack
incident notice — independently. Both on -> CompositeProjector fans out to
both. Either alone -> that projector, unwrapped. Neither -> DryRunProjector,
which logs the action and writes nothing externally.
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
    """Pick the projector(s): ``SIBYL_INCIDENTS_GITHUB`` gates GitHubProjector,
    ``SIBYL_INCIDENTS_SLACK`` gates SlackProjector — independently. Both
    configured -> CompositeProjector([GitHubProjector, SlackProjector])
    (GitHubProjector always first, spec §5.0). Either alone -> that
    projector, unwrapped (a single-element composite would be a
    behavior change for the currently-live GitHub-only production config).
    Neither -> DryRunProjector (unchanged P0 behavior). A selection error
    for either type degrades ONLY that type to absent, never the other."""
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    projectors = []

    if _truthy("SIBYL_INCIDENTS_GITHUB"):
        try:
            from sibyl.monitoring.incident_github import GitHubClient
            from sibyl.monitoring.incident_projector_github import GitHubProjector

            client = GitHubClient.from_env()
            if client is None:
                logger.warning(
                    "SIBYL_INCIDENTS_GITHUB is on but no GH token "
                    "(SIBYL_INCIDENTS_GH_TOKEN unset); GitHub projection disabled"
                )
            else:
                projectors.append(GitHubProjector(client, store))
        except Exception:  # noqa: BLE001 — projector selection must never break wiring
            logger.warning("GitHub projector unavailable", exc_info=True)

    if _truthy("SIBYL_INCIDENTS_SLACK"):
        try:
            from sibyl.monitoring.incident_slack import SlackClient, SlackProjector

            slack_client = SlackClient.from_env()
            if slack_client is None:
                logger.warning(
                    "SIBYL_INCIDENTS_SLACK is on but SLACK_BOT_TOKEN/"
                    "SLACK_CHANNEL_INCIDENTS is unset; Slack projection disabled"
                )
            else:
                projectors.append(SlackProjector(slack_client, store))
        except Exception:  # noqa: BLE001 — projector selection must never break wiring
            logger.warning("Slack projector unavailable", exc_info=True)

    if not projectors:
        return DryRunProjector()
    if len(projectors) == 1:
        return projectors[0]

    from sibyl.monitoring.incident_projector_composite import CompositeProjector

    return CompositeProjector(projectors)


def incidents_enabled() -> bool:
    """Whether this process is configured to record incidents (``SIBYL_INCIDENTS_ENABLED``).
    False means there is no incident side at all; True with ``get_ingress()`` None means
    there should be one but it is unreachable."""
    return _truthy("SIBYL_INCIDENTS_ENABLED")


def build_ingress():  # -> IncidentIngress | None
    if not incidents_enabled():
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
