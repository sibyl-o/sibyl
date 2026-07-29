"""Fan-out projector: routes one incident action to multiple projectors.

The whole reason this exists (P1c): GitHubProjector and SlackProjector must
BOTH see every action, with neither able to break the other. Each
projector's ``.project()`` call is wrapped in its OWN try/except, inside
the loop — NOT one try/except around the whole loop, which would still run
every projector before the one that raises but silently skip every
projector after it. See test_incident_projector_composite.py for the
bidirectional regression tests this asymmetry requires.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class _ProjectorLike(Protocol):
    """Child projectors return None (or any value, which is ignored).

    Only the CompositeProjector's own return value is meaningful: True iff
    all children succeeded.
    """

    def project(self, action: dict[str, Any]) -> None: ...


class CompositeProjector:
    """Fans ``.project(action)`` out to every projector in ``projectors``,
    in list order. Each projector is independently fail-soft."""

    def __init__(self, projectors: list[_ProjectorLike]) -> None:
        self._projectors = projectors

    def project(self, action: dict[str, Any]) -> bool:
        """Fan out; returns True iff EVERY projector succeeded.

        P1c.1: the ingress clears the durable pending_escalation marker only
        on True — a partial failure (e.g. GitHub ok, Slack down) keeps the
        escalation pending so the next recurrence retries it.
        """
        all_ok = True
        for p in self._projectors:
            try:
                p.project(action)
            except Exception:
                all_ok = False
                logger.warning(
                    "CompositeProjector: %s raised on action %r",
                    type(p).__name__,
                    action,
                    exc_info=True,
                )
        return all_ok
