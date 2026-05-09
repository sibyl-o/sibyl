"""Cross-domain Kalshi opportunity scanning.

A unified abstraction for surfacing Kalshi prediction-market opportunities
across all event-driven domains: NHL, MLB, NFL, weather, economics. Each
domain implements :class:`OpportunityScanner` and produces a list of
:class:`EventOpportunity` records with a common shape so the dashboard
renderer is one code path.

Powers ``/api/portal/opportunities/{snapshot,refresh}`` and the Sports
page (which today renders NHL/MLB/NFL; weather and economics will add
their own pages reusing the same renderer).
"""

from .base import (
    DomainStatus,
    EventOpportunity,
    OpportunityScanner,
    OpportunityStatus,
    SeasonStatus,
    compute_edges,
)
from .snapshot import (
    DomainSnapshot,
    OpportunitySnapshot,
    SnapshotCache,
    compute_snapshot,
)

__all__ = [
    "DomainSnapshot",
    "DomainStatus",
    "EventOpportunity",
    "OpportunityScanner",
    "OpportunitySnapshot",
    "OpportunityStatus",
    "SeasonStatus",
    "SnapshotCache",
    "compute_edges",
    "compute_snapshot",
]
