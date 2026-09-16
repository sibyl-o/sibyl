"""Cross-domain correlator — detects shared drivers across domains.

Analyses:
  1. Pairwise Pearson correlation of NAV returns over matching time intervals
  2. Simultaneous domain drawdowns

Market regimes and feature-drift coherence have no input contract here yet.
"""

from __future__ import annotations

import logging
import math
from datetime import UTC, datetime
from itertools import combinations
from typing import Any

logger = logging.getLogger(__name__)


def _pearson(x: list[float], y: list[float]) -> float:
    """Compute Pearson correlation between two lists. Returns 0 if insufficient data."""
    n = min(len(x), len(y))
    if n < 3:
        return 0.0
    x, y = x[:n], y[:n]
    mx = sum(x) / n
    my = sum(y) / n
    cov = sum((xi - mx) * (yi - my) for xi, yi in zip(x, y)) / n
    sx = (sum((xi - mx) ** 2 for xi in x) / n) ** 0.5
    sy = (sum((yi - my) ** 2 for yi in y) / n) ** 0.5
    if sx < 1e-12 or sy < 1e-12:
        return 0.0
    return float(cov / (sx * sy))


class CrossDomainCorrelator:
    """Detects shared drivers and correlated behavior across domains.

    Uses the knowledge graph for historical data and the current snapshot
    for point-in-time analysis.
    """

    def __init__(
        self,
        pnl_correlation_threshold: float = 0.5,
        regime_alignment_window_days: int = 14,
    ) -> None:
        self._pnl_threshold = pnl_correlation_threshold
        self._regime_window = regime_alignment_window_days

    def analyze(
        self,
        snapshot: Any,
        knowledge_graph: Any,
    ) -> dict[str, Any]:
        """Run cross-domain analysis.

        Returns a CrossDomainReport dict with:
          - pnl_correlations: pairwise PnL correlations
          - correlated_pairs: pairs exceeding threshold
          - regime_alignment: fraction of domains in same regime
          - active_domains: domains with trades
          - risk_flags: list of detected cross-domain risks
        """
        report: dict[str, Any] = {
            "pnl_correlations": {},
            "correlated_pairs": [],
            "regime_alignment": None,
            "correlation_basis": "matched_interval_nav_returns_v1",
            "active_domains": [],
            "risk_flags": [],
            "drawdown_convergence": False,
        }

        active = [d for d, s in snapshot.domains.items() if s.trade_count > 0]
        report["active_domains"] = active

        if len(active) < 2:
            return report

        # 1. PnL correlations from knowledge graph history
        pnl_series = self._get_equity_series(active, knowledge_graph)
        correlations, correlated_pairs = self._compute_pnl_correlations(
            active,
            pnl_series,
        )
        report["pnl_correlations"] = correlations
        report["correlated_pairs"] = correlated_pairs

        # Log to knowledge graph
        for key, corr in correlations.items():
            if corr is None:
                continue
            a, b = key.split(":", 1)
            knowledge_graph.log_cross_domain_corr(a, b, pnl_corr=corr)

        # 2. Regime alignment (from current snapshot)
        report["regime_alignment"] = self._compute_regime_alignment(snapshot)

        # 3. Drawdown convergence (multiple domains drawing down simultaneously)
        report["drawdown_convergence"] = self._check_drawdown_convergence(
            snapshot,
            active,
        )

        # 4. Risk flags
        if correlated_pairs:
            report["risk_flags"].append(f"High PnL correlation detected: {correlated_pairs}")
        if report["drawdown_convergence"]:
            report["risk_flags"].append(
                "Multiple domains drawing down simultaneously — possible shared driver"
            )
        if report["regime_alignment"] is not None and report["regime_alignment"] > 0.8:
            report["risk_flags"].append("Strong regime alignment across domains — systematic risk")

        return report

    def _get_equity_series(
        self,
        domains: list[str],
        knowledge_graph: Any,
    ) -> dict[str, dict[datetime, float | None]]:
        """Preserve snapshot times and invalid points so returns cannot bridge gaps."""
        series: dict[str, dict[datetime, float | None]] = {}
        for domain in domains:
            trend = knowledge_graph.domain_trend(
                domain,
                days=self._regime_window,
            )
            points: dict[datetime, float | None] = {}
            for point in trend:
                try:
                    ts = datetime.fromisoformat(str(point["ts"]))
                    # The KG stores UTC snapshot times in a TIMESTAMP column.
                    ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
                except (KeyError, TypeError, ValueError):
                    # An unlocatable gap makes this domain's intervals unknown.
                    points = {}
                    break
                try:
                    nav = float(point["equity_cents"])
                    value = nav if math.isfinite(nav) and nav > 0 else None
                except (KeyError, TypeError, ValueError, OverflowError):
                    value = None
                # Duplicate snapshots are ambiguous, including identical repeats.
                points[ts] = None if ts in points else value
            series[domain] = points
        return series

    def _compute_pnl_correlations(
        self,
        domains: list[str],
        pnl_series: dict[str, dict[datetime, float | None]],
    ) -> tuple[dict[str, float | None], list[list]]:
        """Pair returns by both endpoints; unknown evidence stays null."""
        correlations: dict[str, float | None] = {}
        correlated: list[list] = []
        returns: dict[str, dict[tuple[datetime, datetime], float]] = {}
        for domain, points in pnl_series.items():
            ordered = sorted(points.items())
            returns[domain] = {}
            for (start, previous), (end, current) in zip(ordered, ordered[1:]):
                if previous is not None and current is not None:
                    change = current / previous - 1.0
                    if math.isfinite(change):
                        returns[domain][(start, end)] = change

        for a, b in combinations(domains, 2):
            ra, rb = returns.get(a, {}), returns.get(b, {})
            intervals = sorted(ra.keys() & rb.keys())
            sa, sb = [ra[t] for t in intervals], [rb[t] for t in intervals]
            if len(intervals) < 3 or max(sa) - min(sa) < 1e-12 or max(sb) - min(sb) < 1e-12:
                correlations[f"{a}:{b}"] = None
                continue
            corr = _pearson(sa, sb)
            correlations[f"{a}:{b}"] = round(corr, 4)
            if abs(corr) > self._pnl_threshold:
                correlated.append([a, b, round(corr, 4)])

        return correlations, correlated

    @staticmethod
    def _compute_regime_alignment(snapshot: Any) -> None:
        """Unavailable: DomainSnapshot has no comparable market-regime field."""
        return None

    @staticmethod
    def _check_drawdown_convergence(
        snapshot: Any,
        active: list[str],
        threshold: float = 0.03,
    ) -> bool:
        """Check if 3+ domains are drawing down beyond threshold simultaneously."""
        if len(active) < 3:
            return False
        drawing_down = sum(1 for d in active if snapshot.domains[d].drawdown_pct > threshold)
        return drawing_down >= 3
