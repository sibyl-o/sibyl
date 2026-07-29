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
    def project(self, action: dict[str, Any]) -> None: ...


class CompositeProjector:
    """Fans ``.project(action)`` out to every projector in ``projectors``,
    in list order. Each projector is independently fail-soft."""

    def __init__(self, projectors: list[_ProjectorLike]) -> None:
        self._projectors = projectors

    def project(self, action: dict[str, Any]) -> None:
        for p in self._projectors:
            try:
                p.project(action)
            except Exception:
                logger.warning(
                    "CompositeProjector: %s raised on action %r",
                    type(p).__name__,
                    action,
                    exc_info=True,
                )
