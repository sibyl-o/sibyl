"""Tests for multi-city spatial correlation edge scanner."""

from __future__ import annotations

import pytest

from sibyl.domains.weather.spatial_correlation import (
    CITY_ADJACENCY,
    SpatialEdgeScanner,
)


class TestCityAdjacency:
    """City adjacency graph structure."""

    def test_bidirectional(self) -> None:
        """If A→B, then B→A (graph is undirected)."""
        for city, neighbors in CITY_ADJACENCY.items():
            for neighbor in neighbors:
                assert city in CITY_ADJACENCY.get(neighbor, []), (
                    f"{city}→{neighbor} but not {neighbor}→{city}"
                )

    def test_all_cities_present(self) -> None:
        """All 15 Kalshi cities are in the graph."""
        expected = {
            "ATL",
            "BOS",
            "CHI",
            "DCA",
            "DEN",
            "DFW",
            "DTW",
            "LAX",
            "MIA",
            "MSP",
            "NYC",
            "PHX",
            "SEA",
            "SFO",
            "STL",
        }
        assert set(CITY_ADJACENCY.keys()) == expected

    def test_chi_neighbors(self) -> None:
        assert set(CITY_ADJACENCY["CHI"]) == {"DTW", "MSP", "STL"}

    def test_no_self_loops(self) -> None:
        for city, neighbors in CITY_ADJACENCY.items():
            assert city not in neighbors


class TestSpatialEdgeScanner:
    """Edge detection from forecast shift lags."""

    def test_large_shift_detects_lag(self) -> None:
        """CHI drops 7F, DTW only drops 1F → lag of 6F."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        edges = scanner.scan(
            {"CHI": -7.0, "DTW": -1.0, "MSP": 0.0},
            target_date="2026-01-15",
        )
        assert len(edges) >= 1
        chi_dtw = [e for e in edges if e.source_city == "CHI" and e.target_city == "DTW"]
        assert len(chi_dtw) == 1
        assert chi_dtw[0].lag_f == pytest.approx(6.0)
        assert chi_dtw[0].estimated_edge_cents == 12  # 6 * 2

    def test_small_shift_ignored(self) -> None:
        """Shifts below min_shift_f are not analyzed."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0)
        edges = scanner.scan({"CHI": -2.0, "DTW": 0.0})
        assert len(edges) == 0

    def test_no_lag_no_edge(self) -> None:
        """All cities shift equally → no lag anywhere."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        # Give every city the same shift to eliminate all lags
        all_shifted = {city: -5.0 for city in CITY_ADJACENCY}
        edges = scanner.scan(all_shifted)
        assert len(edges) == 0

    def test_multiple_neighbors(self) -> None:
        """CHI has 3 neighbors — scan all of them."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        edges = scanner.scan({"CHI": -8.0})
        # DTW, MSP, STL — all shift=0 → lag=8 for each
        targets = {e.target_city for e in edges}
        assert targets == {"DTW", "MSP", "STL"}

    def test_positive_shift(self) -> None:
        """Warming shift also detected."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        edges = scanner.scan({"NYC": 6.0, "BOS": 1.0})
        assert len(edges) >= 1
        assert edges[0].source_shift_f == 6.0

    def test_cents_per_degree_configurable(self) -> None:
        """Custom cents_per_degree scales edge estimate."""
        scanner = SpatialEdgeScanner(
            min_shift_f=3.0,
            min_lag_f=2.0,
            cents_per_degree=5,
        )
        edges = scanner.scan({"CHI": -6.0, "DTW": 0.0})
        assert edges[0].estimated_edge_cents == 30  # 6 * 5

    def test_min_lag_configurable(self) -> None:
        """High min_lag filters out small lags."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=5.0)
        # All CHI neighbors shift enough to stay within min_lag
        edges = scanner.scan({"CHI": -5.0, "DTW": -2.0, "MSP": -3.0, "STL": -3.0})
        # DTW lag=3, MSP lag=2, STL lag=2 — all <5 → no edges
        assert len(edges) == 0

    def test_unknown_city_no_crash(self) -> None:
        """City not in adjacency graph → no edges, no crash."""
        scanner = SpatialEdgeScanner()
        edges = scanner.scan({"TOKYO": -10.0})
        assert len(edges) == 0

    def test_get_neighbors(self) -> None:
        assert SpatialEdgeScanner.get_neighbors("CHI") == ["DTW", "MSP", "STL"]
        assert SpatialEdgeScanner.get_neighbors("TOKYO") == []

    def test_target_date_propagated(self) -> None:
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        edges = scanner.scan(
            {"CHI": -8.0},
            target_date="2026-01-15",
        )
        assert all(e.target_date == "2026-01-15" for e in edges)

    def test_coast_to_coast_isolation(self) -> None:
        """SEA and MIA are not connected — no edges between them."""
        scanner = SpatialEdgeScanner(min_shift_f=3.0, min_lag_f=2.0)
        edges = scanner.scan({"SEA": -10.0, "MIA": 0.0})
        # SEA only connected to SFO, not MIA
        targets = {e.target_city for e in edges}
        assert "MIA" not in targets
        assert "SFO" in targets
