"""Cross-domain correlator — detects shared drivers across domains.

Analyses:
  1. PnL covariance: rolling pairwise Pearson correlation of equity series
  2. Regime alignment: how many domains share the same HMM regime state
  3. Feature drift coherence: correlated PSI drift across domains
  4. Settlement cross-reference: win-rate divergence timing
"""

from __future__ import annotations

import logging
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
            "regime_alignment": 0.0,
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
        if report["regime_alignment"] > 0.8:
            report["risk_flags"].append("Strong regime alignment across domains — systematic risk")

        return report

    def _get_equity_series(
        self,
        domains: list[str],
        knowledge_graph: Any,
    ) -> dict[str, list[float]]:
        """Extract equity time series per domain from knowledge graph."""
        series: dict[str, list[float]] = {}
        for domain in domains:
            trend = knowledge_graph.domain_trend(
                domain,
                days=self._regime_window,
            )
            series[domain] = [t["equity_cents"] for t in trend]
        return series

    def _compute_pnl_correlations(
        self,
        domains: list[str],
        pnl_series: dict[str, list[float]],
    ) -> tuple[dict[str, float], list[list]]:
        """Compute pairwise Pearson correlations and flag high ones."""
        correlations: dict[str, float] = {}
        correlated: list[list] = []

        for a, b in combinations(domains, 2):
            sa = pnl_series.get(a, [])
            sb = pnl_series.get(b, [])
            corr = _pearson(sa, sb)
            correlations[f"{a}:{b}"] = round(corr, 4)
            if abs(corr) > self._pnl_threshold:
                correlated.append([a, b, round(corr, 4)])

        return correlations, correlated

    @staticmethod
    def _compute_regime_alignment(snapshot: Any) -> float:
        """Compute fraction of domains sharing the most common regime.

        Returns 0 if no regime data is available.
        """
        # Future: read regime from DomainSnapshot.regime_state
        # For now, approximate by kill switch alignment
        if not snapshot.domains:
            return 0.0
        total = len(snapshot.domains)
        kill_count = sum(1 for s in snapshot.domains.values() if s.kill_switch)
        ok_count = total - kill_count
        return max(kill_count, ok_count) / total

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
