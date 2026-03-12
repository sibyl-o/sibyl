"""Spatial correlation edge scanner for weather prediction markets.

Weather systems move regionally. When city A's forecast shifts significantly
between GFS runs, adjacent cities' contracts may not have repriced yet.

Usage:
    scanner = SpatialEdgeScanner()
    edges = scanner.scan(
        forecast_shifts={"CHI": -7.2, "DTW": -1.0, "MSP": -0.5},
        market_prices={"DTW": 45, "MSP": 50},
        min_shift_f=3.0,
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Regional adjacency graph — cities connected by common weather systems.
# Edge = same synoptic weather system affects both within 6-12h.
CITY_ADJACENCY: dict[str, list[str]] = {
    "CHI": ["DTW", "MSP", "STL"],
    "DTW": ["CHI", "BOS"],
    "MSP": ["CHI", "DEN"],
    "NYC": ["BOS", "DCA"],
    "BOS": ["NYC", "DTW"],
    "DCA": ["NYC", "ATL"],
    "ATL": ["DCA", "STL", "MIA", "DFW"],
    "STL": ["CHI", "ATL", "DFW"],
    "DFW": ["ATL", "STL", "PHX"],
    "PHX": ["DFW", "LAX"],
    "LAX": ["PHX", "SFO"],
    "SFO": ["LAX", "SEA"],
    "SEA": ["SFO"],
    "DEN": ["MSP"],
    "MIA": ["ATL"],
}


@dataclass
class SpatialEdge:
    """A detected spatial lag opportunity between adjacent cities."""

    source_city: str  # City whose forecast shifted
    target_city: str  # Adjacent city that may be lagging
    source_shift_f: float  # Temperature shift in source (°F)
    target_shift_f: float  # Temperature shift in target (°F, if available)
    lag_f: float  # Expected lag = source_shift - target_shift
    estimated_edge_cents: int  # Approximate edge based on lag magnitude
    target_date: str = ""


class SpatialEdgeScanner:
    """Detect spatial lag opportunities from inter-run forecast shifts.

    When a weather system causes a large shift in city A's forecast,
    adjacent city B may not have repriced. The "lag" is the difference
    between what happened to A and what happened to B.
    """

    def __init__(
        self,
        *,
        min_shift_f: float = 3.0,
        min_lag_f: float = 2.0,
        cents_per_degree: int = 2,
    ) -> None:
        """Args:
        min_shift_f: Minimum forecast shift to trigger analysis.
        min_lag_f: Minimum lag between source and target to signal.
        cents_per_degree: Edge estimate per degree of lag.
        """
        self._min_shift = min_shift_f
        self._min_lag = min_lag_f
        self._cents_per_degree = cents_per_degree

    def scan(
        self,
        forecast_shifts: dict[str, float],
        *,
        target_date: str = "",
    ) -> list[SpatialEdge]:
        """Scan for spatial lag opportunities.

        Args:
            forecast_shifts: City code → temperature shift (°F) between
                the current and previous GFS run (positive = warmer).
            target_date: ISO date for the contracts.

        Returns:
            List of SpatialEdge opportunities where the lag suggests
            adjacent city contracts haven't repriced.
        """
        edges: list[SpatialEdge] = []

        for source, shift in forecast_shifts.items():
            if abs(shift) < self._min_shift:
                continue

            neighbors = CITY_ADJACENCY.get(source.upper(), [])
            for target in neighbors:
                target_shift = forecast_shifts.get(target, 0.0)
                lag = abs(shift) - abs(target_shift)

                if lag < self._min_lag:
                    continue

                estimated_edge = int(lag * self._cents_per_degree)

                edges.append(
                    SpatialEdge(
                        source_city=source.upper(),
                        target_city=target,
                        source_shift_f=shift,
                        target_shift_f=target_shift,
                        lag_f=lag,
                        estimated_edge_cents=estimated_edge,
                        target_date=target_date,
                    )
                )

        if edges:
            logger.info(
                "Spatial edge scanner: %d lag opportunities from %d shifted cities",
                len(edges),
                sum(1 for s in forecast_shifts.values() if abs(s) >= self._min_shift),
            )

        return edges

    @staticmethod
    def get_neighbors(city: str) -> list[str]:
        """Return adjacent cities for a given city code."""
        return CITY_ADJACENCY.get(city.upper(), [])
