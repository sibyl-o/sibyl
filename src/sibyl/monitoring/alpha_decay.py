"""Alpha decay monitor -- signal edge half-life tracking.

Tracks how quickly prediction edge (model_prob - market_price) decays
from signal generation to fill to settlement.  Fast decay -> signals
are already priced in and have limited alpha.

Usage::

    analyzer = AlphaDecayAnalyzer(log_dir="logs/trading")
    report = analyzer.analyze()
    print(f"Half-life: {report.estimated_half_life_minutes}")

CLI::

    sibyl monitor alpha-decay --log-dir logs/trading
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class AlphaDecayReport:
    """Summary of alpha decay analysis."""

    mean_initial_edge_cents: float = 0.0
    mean_edge_at_fill_cents: float = 0.0
    estimated_half_life_minutes: float | None = None
    n_signals: int = 0


class AlphaDecayAnalyzer:
    """Analyze how quickly signal edge decays over time."""

    def __init__(self, log_dir: str = "logs/trading") -> None:
        self._log_dir = log_dir

    def _get_engine(self) -> Any:
        """Lazy-load LogQueryEngine (requires duckdb)."""
        from sibyl.monitoring.log_query import LogQueryEngine

        return LogQueryEngine(self._log_dir)

    def analyze(self) -> AlphaDecayReport:
        """Match signals -> fills by trace_id, compute edge decay.

        For each approved signal, find the matching fill and compute:
        - initial_edge: signal's edge_cents
        - edge_at_fill: model_prob*100 - fill_price (edge remaining at execution)

        Returns:
            AlphaDecayReport with aggregate statistics.
        """
        try:
            engine = self._get_engine()
        except ImportError:
            logger.warning("duckdb not installed, cannot analyze alpha decay")
            return AlphaDecayReport()

        try:
            signals_df = engine.signals(last_n=10000)
            fills_df = engine.fills()
        except Exception:
            return AlphaDecayReport()

        if signals_df.empty or fills_df.empty:
            return AlphaDecayReport()

        # Filter approved signals only
        if "approved" in signals_df.columns:
            signals_df = signals_df[signals_df["approved"] == True]  # noqa: E712

        if signals_df.empty:
            return AlphaDecayReport()

        # Merge on trace_id to pair signals with their fills
        if "trace_id" not in signals_df.columns or "trace_id" not in fills_df.columns:
            return AlphaDecayReport(n_signals=len(signals_df))

        merged = signals_df.merge(
            fills_df[["trace_id", "price_cents"]],
            on="trace_id",
            how="inner",
            suffixes=("_signal", "_fill"),
        )

        if merged.empty:
            return AlphaDecayReport(n_signals=len(signals_df))

        # Compute edge at fill time
        initial_edges = merged["edge_cents"].abs().astype(float)
        if "model_prob" in merged.columns and "price_cents_fill" in merged.columns:
            model_cents = (merged["model_prob"] * 100).astype(float)
            fill_price = merged["price_cents_fill"].astype(float)
            edge_at_fill = (model_cents - fill_price).abs()
        else:
            edge_at_fill = initial_edges

        return AlphaDecayReport(
            mean_initial_edge_cents=float(initial_edges.mean()),
            mean_edge_at_fill_cents=float(edge_at_fill.mean()),
            estimated_half_life_minutes=None,  # TODO: exponential fit
            n_signals=len(merged),
        )
