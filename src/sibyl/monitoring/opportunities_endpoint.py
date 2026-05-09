"""Bridge between the FastAPI portal endpoints and the opportunities cache.

Owns the process-lifetime :class:`SnapshotCache` singleton so that
multiple HTTP handlers share one cache + one persistent file. Lives at
``monitoring/`` (not inside ``opportunities/``) so the FastAPI module
can import it without forcing the optional ``dashboard`` extra to
import on the opportunities package directly.

Scanner registry — v1 ships sports only (NHL fully implemented; MLB +
NFL status-only). Weather + economics scanners will register here once
they implement :class:`OpportunityScanner`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.monitoring.opportunities import OpportunityScanner, SnapshotCache

logger = logging.getLogger(__name__)

_cache: "SnapshotCache | None" = None


def _build_default_scanners() -> "list[OpportunityScanner]":
    """Default scanner set: NHL/MLB/NFL.

    Each scanner is constructed fresh per refresh so transient state
    (HTTP clients, DB connections) doesn't leak across runs. The model
    artifact load is cached *inside* the scanner instance for a single
    scan.
    """
    from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner
    from sibyl.monitoring.opportunities.nfl import NFLOpportunityScanner
    from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner

    return [
        NHLOpportunityScanner(),
        MLBOpportunityScanner(),
        NFLOpportunityScanner(),
    ]


def get_cache() -> "SnapshotCache":
    """Process-lifetime cache singleton."""
    global _cache
    if _cache is None:
        from sibyl.monitoring.opportunities import SnapshotCache

        _cache = SnapshotCache(_build_default_scanners)
    return _cache


def reset_cache() -> None:
    """Test-only: drop the singleton so a fresh cache is built next call."""
    global _cache
    _cache = None
