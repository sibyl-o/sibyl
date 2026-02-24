"""Alpha decay monitor -- signal edge half-life tracking.

Tracks how quickly prediction edge (model_prob - market_price) decays
from signal generation to fill to settlement.  Fast decay -> signals
are already priced in and have limited alpha.

The half-life is estimated by fitting an exponential decay model to
the edge ratio (edge_at_fill / initial_edge) as a function of the
time delta between signal generation and fill execution.  The model
is linearized as ``ln(ratio) = -lambda * t`` and solved via numpy
least-squares (polyfit degree 1).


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

import numpy as np

logger = logging.getLogger(__name__)

_MIN_OBS_FOR_FIT = 5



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

        # Include timestamp from fills for time-delta computation
        fill_cols = ["trace_id", "price_cents"]
        if "timestamp" in fills_df.columns:
            fill_cols.append("timestamp")

        merged = signals_df.merge(
            fills_df[fill_cols],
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

        # --- Exponential decay fit for half-life estimation ---
        estimated_half_life_minutes = _fit_half_life(merged, initial_edges, edge_at_fill)

        return AlphaDecayReport(
            mean_initial_edge_cents=float(initial_edges.mean()),
            mean_edge_at_fill_cents=float(edge_at_fill.mean()),
            estimated_half_life_minutes=estimated_half_life_minutes,
            n_signals=len(merged),
        )


def _fit_half_life(
    merged: Any,
    initial_edges: Any,
    edge_at_fill: Any,
) -> float | None:
    """Fit exponential decay model to edge ratios vs time deltas.

    Linearizes ``edge(t) = edge_0 * exp(-lambda * t)`` as
    ``ln(edge/edge_0) = -lambda * t`` and solves via numpy polyfit.

    Returns the half-life in minutes, or None if the fit is not
    possible (insufficient data, no decay, missing timestamps).
    """
    import pandas as pd

    # Determine timestamp columns after merge (suffixes: _signal / _fill)
    ts_signal_col: str | None = None
    ts_fill_col: str | None = None

    if "timestamp_signal" in merged.columns and "timestamp_fill" in merged.columns:
        ts_signal_col = "timestamp_signal"
        ts_fill_col = "timestamp_fill"
    elif "timestamp" in merged.columns and "timestamp_fill" in merged.columns:
        # If signals had no collision (renamed), timestamp stays as-is
        ts_signal_col = "timestamp"
        ts_fill_col = "timestamp_fill"
    else:
        return None

    try:
        signal_ts = pd.to_datetime(merged[ts_signal_col], errors="coerce")
        fill_ts = pd.to_datetime(merged[ts_fill_col], errors="coerce")
    except Exception:
        return None

    time_deltas_minutes = (fill_ts - signal_ts).dt.total_seconds() / 60.0

    # Filter valid observations: positive edges and non-NaN time deltas
    valid_mask = (
        (initial_edges > 0)
        & (edge_at_fill > 0)
        & time_deltas_minutes.notna()
        & (time_deltas_minutes >= 0)
    )

    if valid_mask.sum() < _MIN_OBS_FOR_FIT:
        return None

    decay_ratios = edge_at_fill[valid_mask].values / initial_edges[valid_mask].values
    # Clamp to (0, 1] — ratios > 1 mean edge grew, which is fine for the fit
    # but we clamp the lower bound to avoid log(0)
    decay_ratios = np.clip(decay_ratios, 1e-9, None)
    ln_ratios = np.log(decay_ratios)
    t_minutes = time_deltas_minutes[valid_mask].values.astype(float)

    if np.std(t_minutes) < 1e-9:
        # All fills at the same time — no information for decay rate
        return None

    try:
        # Linear regression: ln(ratio) = intercept + slope * t
        # For pure decay: slope = -lambda (negative)
        coeffs = np.polyfit(t_minutes, ln_ratios, 1)
    except (np.linalg.LinAlgError, ValueError):
        return None

    slope = coeffs[0]

    # slope must be negative for decay (lambda positive)
    if slope >= -1e-9:
        return None

    lambda_val = -slope
    half_life = float(np.log(2) / lambda_val)

    # Sanity check: half-life should be positive and finite
    if not (np.isfinite(half_life) and half_life > 0):
        return None

    return half_life
