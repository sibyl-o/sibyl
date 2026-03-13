"""130/30 active extension portfolio construction.

Constructs long 130% / short 30% portfolios with sector-neutral constraints
and tracking error budget.  This is a standard institutional technique that
allows a portfolio manager to express negative views via shorting while
maintaining 100% net exposure.

The builder ranks stocks by alpha score, assigns the top tier to long
positions (130% budget) and the bottom tier to short positions (30% budget).
Sector neutrality is enforced by clipping each sector's net tilt relative
to the benchmark within ``max_sector_tilt``.

References:
    Clarke, de Silva & Thorley (2002). "Portfolio Constraints and the
    Fundamental Law of Active Management." *Financial Analysts Journal*.
    Lo & Patel (2008). "130/30: The New Long-Only." *Journal of Portfolio
    Management*.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration & result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActiveExtensionConfig:
    """Configuration for 130/30 active extension portfolio.

    Attributes:
        long_budget: Total gross long exposure (default 1.30 = 130%).
        short_budget: Total gross short exposure (default 0.30 = 30%).
        max_single_weight: Maximum absolute weight for any single name.
        sector_neutral: Whether to enforce sector neutrality vs benchmark.
        max_sector_tilt: Maximum net sector weight deviation from benchmark.
        tracking_error_target: Annualized tracking error budget (informational).
    """

    long_budget: float = 1.30
    short_budget: float = 0.30
    max_single_weight: float = 0.05
    sector_neutral: bool = True
    max_sector_tilt: float = 0.05
    tracking_error_target: float = 0.03


@dataclass
class ActiveExtensionResult:
    """Result of active extension portfolio construction.

    Attributes:
        weights: Ticker -> net weight (positive=long, negative=short).
        long_weights: Ticker -> weight for long positions only.
        short_weights: Ticker -> weight for short positions only (negative).
        gross_exposure: Sum of absolute weights (target: long_budget + short_budget).
        net_exposure: Sum of weights (target: 1.0).
        active_share: Half the sum of |w_i - b_i| vs benchmark.
        sector_tilts: Sector -> net tilt vs benchmark.
    """

    weights: dict[str, float] = field(default_factory=dict)
    long_weights: dict[str, float] = field(default_factory=dict)
    short_weights: dict[str, float] = field(default_factory=dict)
    gross_exposure: float = 0.0
    net_exposure: float = 0.0
    active_share: float = 0.0
    sector_tilts: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------


class ActiveExtensionBuilder:
    """Construct 130/30 active extension portfolios from alpha scores.

    Usage::

        builder = ActiveExtensionBuilder(ActiveExtensionConfig())
        result = builder.construct(
            alpha_scores={"AAPL": 1.2, "MSFT": 0.8, ...},
            sectors={"AAPL": "Technology", "MSFT": "Technology", ...},
            benchmark_weights={"AAPL": 0.07, "MSFT": 0.06, ...},
        )
    """

    def __init__(self, config: ActiveExtensionConfig | None = None) -> None:
        self._config = config or ActiveExtensionConfig()

    @property
    def config(self) -> ActiveExtensionConfig:
        return self._config

    def construct(
        self,
        alpha_scores: dict[str, float],
        sectors: dict[str, str],
        benchmark_weights: dict[str, float] | None = None,
    ) -> ActiveExtensionResult:
        """Build a 130/30 portfolio from alpha scores.

        Parameters
        ----------
        alpha_scores : dict[str, float]
            Ticker -> alpha signal (higher = more attractive for long).
        sectors : dict[str, str]
            Ticker -> GICS sector name.
        benchmark_weights : dict[str, float] | None
            Ticker -> benchmark weight (sums to ~1.0).  If ``None``,
            equal weight is used.

        Returns
        -------
        ActiveExtensionResult
        """
        if not alpha_scores:
            return ActiveExtensionResult()

        tickers = list(alpha_scores.keys())
        n = len(tickers)

        # Fallback: equal-weight benchmark
        if benchmark_weights is None:
            benchmark_weights = {t: 1.0 / n for t in tickers}

        # Step 1: rank and assign raw long/short weights
        long_w, short_w = self._rank_and_assign(alpha_scores)

        # Merge into combined weight dict
        weights = {}
        for t in tickers:
            weights[t] = long_w.get(t, 0.0) + short_w.get(t, 0.0)

        # Step 2: clip single-name exposure and renormalize.
        # Compute effective cap: the configured cap may be infeasible if
        # the universe is too small (e.g., 2 stocks with cap=0.05 and
        # long_budget=1.30). In that case, relax the cap to allow the
        # budget constraint to hold.
        n_long_pos = sum(1 for w in weights.values() if w > 0)
        n_short_pos = sum(1 for w in weights.values() if w < 0)
        min_long_cap = (
            self._config.long_budget / n_long_pos if n_long_pos > 0 else 1.0
        )
        min_short_cap = (
            self._config.short_budget / n_short_pos
            if n_short_pos > 0
            else 1.0
        )
        effective_cap = max(
            self._config.max_single_weight,
            min_long_cap,
            min_short_cap,
        )

        for _ in range(10):
            weights = self._clip_single_name(weights, cap=effective_cap)
            weights = self._renormalize(weights)
            if all(
                abs(w) <= effective_cap + 1e-12
                for w in weights.values()
            ):
                break

        # Step 3: sector neutrality — adjust tilts while preserving budgets
        if self._config.sector_neutral:
            weights = self._apply_sector_neutrality(
                weights, sectors, benchmark_weights
            )
            # Re-normalize after sector adjustments
            weights = self._renormalize(weights)

        # Decompose into long/short
        long_weights = {t: w for t, w in weights.items() if w > 0.0}
        short_weights = {t: w for t, w in weights.items() if w < 0.0}

        gross = sum(abs(w) for w in weights.values())
        net = sum(weights.values())
        active_share = self._compute_active_share(weights, benchmark_weights)
        sector_tilts = self._compute_sector_tilts(
            weights, sectors, benchmark_weights
        )

        logger.info(
            "ActiveExtension: %d long, %d short, gross=%.2f, net=%.4f, "
            "active_share=%.4f",
            len(long_weights),
            len(short_weights),
            gross,
            net,
            active_share,
        )

        return ActiveExtensionResult(
            weights=weights,
            long_weights=long_weights,
            short_weights=short_weights,
            gross_exposure=gross,
            net_exposure=net,
            active_share=active_share,
            sector_tilts=sector_tilts,
        )

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _rank_and_assign(
        self, scores: dict[str, float]
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Rank tickers by alpha and assign long/short weights.

        Top-ranked tickers get long weight proportional to their rank,
        bottom-ranked tickers get short weight.

        Returns (long_weights, short_weights) where short weights are negative.
        """
        sorted_tickers = sorted(
            scores.items(), key=lambda x: x[1], reverse=True
        )
        n = len(sorted_tickers)

        if n == 1:
            # Single stock: fully long, no short
            ticker = sorted_tickers[0][0]
            return {ticker: self._config.long_budget}, {}

        # Number of shorts: ~bottom 20% of universe, but enough to
        # respect max_single_weight cap.
        cap = self._config.max_single_weight
        min_short = math.ceil(self._config.short_budget / cap) if cap > 0 else 1
        min_long = math.ceil(self._config.long_budget / cap) if cap > 0 else 1
        n_short = max(1, n // 5, min(min_short, n - 1))
        n_long = n - n_short
        # Also ensure enough long positions for the cap
        if n_long < min_long and n > min_long:
            n_long = min_long
            n_short = n - n_long

        # Long weights: score-proportional among top tickers
        long_tickers = sorted_tickers[:n_long]
        long_scores = np.array([s for _, s in long_tickers], dtype=float)

        # Shift scores so all are positive for proportional weighting
        score_min = long_scores.min()
        shifted = long_scores - score_min + 1e-8
        total_shifted = shifted.sum()

        long_weights: dict[str, float] = {}
        if total_shifted > 1e-15:
            for i, (ticker, _) in enumerate(long_tickers):
                long_weights[ticker] = float(
                    shifted[i] / total_shifted * self._config.long_budget
                )
        else:
            # All scores identical: equal weight
            for ticker, _ in long_tickers:
                long_weights[ticker] = self._config.long_budget / n_long

        # Short weights: equal weight among bottom tickers (negative)
        short_per = self._config.short_budget / n_short
        short_weights: dict[str, float] = {}
        for ticker, _ in sorted_tickers[n_long:]:
            short_weights[ticker] = -short_per

        return long_weights, short_weights

    def _clip_single_name(
        self, weights: dict[str, float], cap: float | None = None
    ) -> dict[str, float]:
        """Clip each position to *cap* (default: max_single_weight).

        Iteratively clips positions exceeding the cap and redistributes
        excess to uncapped positions, repeating until all are within bounds.
        """
        if cap is None:
            cap = self._config.max_single_weight
        result = dict(weights)

        for _ in range(20):  # max iterations to prevent infinite loop
            any_clipped = False

            # Separate long and short for independent clipping
            for sign in (1, -1):
                excess = 0.0
                uncapped: list[str] = []

                for t, w in result.items():
                    if sign == 1 and w > cap:
                        excess += w - cap
                        result[t] = cap
                        any_clipped = True
                    elif sign == -1 and w < -cap:
                        excess += abs(w) - cap
                        result[t] = -cap
                        any_clipped = True
                    elif (sign == 1 and 0 < w < cap) or (
                        sign == -1 and -cap < w < 0
                    ):
                        uncapped.append(t)

                # Redistribute excess proportionally
                if excess > 1e-15 and uncapped:
                    total_uncapped = sum(abs(result[t]) for t in uncapped)
                    if total_uncapped > 1e-15:
                        for t in uncapped:
                            share = abs(result[t]) / total_uncapped
                            if sign == 1:
                                result[t] += excess * share
                            else:
                                result[t] -= excess * share

            if not any_clipped:
                break

        return result

    def _apply_sector_neutrality(
        self,
        weights: dict[str, float],
        sectors: dict[str, str],
        benchmark: dict[str, float],
    ) -> dict[str, float]:
        """Adjust weights so each sector's net tilt stays within bounds.

        Transfers weight within each sector from overweight to underweight
        positions, keeping each ticker's sign (long/short) intact.
        """
        max_tilt = self._config.max_sector_tilt

        # Group tickers by sector
        sector_tickers: dict[str, list[str]] = {}
        for t in weights:
            sec = sectors.get(t, "Unknown")
            sector_tickers.setdefault(sec, []).append(t)

        # Compute benchmark sector weights
        bench_sector: dict[str, float] = {}
        for t, w in benchmark.items():
            sec = sectors.get(t, "Unknown")
            bench_sector[sec] = bench_sector.get(sec, 0.0) + w

        adjusted = dict(weights)

        for sec, tickers in sector_tickers.items():
            port_sector_w = sum(adjusted[t] for t in tickers)
            bench_w = bench_sector.get(sec, 0.0)
            tilt = port_sector_w - bench_w

            if abs(tilt) <= max_tilt:
                continue

            # We need to reduce the tilt by (|tilt| - max_tilt)
            target_tilt = max_tilt if tilt > 0 else -max_tilt
            reduction = tilt - target_tilt  # amount to remove from sector

            # Spread the reduction proportionally across sector positions,
            # but never flip a position's sign.
            if abs(port_sector_w) > 1e-15:
                for t in tickers:
                    w = adjusted[t]
                    share = w / port_sector_w
                    new_w = w - reduction * share
                    # Don't flip signs
                    if w > 0:
                        adjusted[t] = max(0.0, new_w)
                    elif w < 0:
                        adjusted[t] = min(0.0, new_w)
                    else:
                        adjusted[t] = 0.0

        return adjusted

    def _renormalize(self, weights: dict[str, float]) -> dict[str, float]:
        """Re-normalize so longs sum to long_budget, shorts to -short_budget."""
        long_sum = sum(w for w in weights.values() if w > 0)
        short_sum = sum(abs(w) for w in weights.values() if w < 0)

        result = {}
        for t, w in weights.items():
            if w > 0 and long_sum > 1e-15:
                result[t] = w / long_sum * self._config.long_budget
            elif w < 0 and short_sum > 1e-15:
                result[t] = -(abs(w) / short_sum * self._config.short_budget)
            else:
                # Zero-weight positions: exclude from result
                pass

        return result

    def _compute_active_share(
        self,
        weights: dict[str, float],
        benchmark: dict[str, float],
    ) -> float:
        """Compute active share: 0.5 * sum(|w_i - b_i|).

        Active share measures how different the portfolio is from the
        benchmark. 0.0 = index fund, 1.0 = completely different.
        """
        all_tickers = set(weights) | set(benchmark)
        total = 0.0
        for t in all_tickers:
            w = weights.get(t, 0.0)
            b = benchmark.get(t, 0.0)
            total += abs(w - b)
        return 0.5 * total

    def _compute_sector_tilts(
        self,
        weights: dict[str, float],
        sectors: dict[str, str],
        benchmark: dict[str, float],
    ) -> dict[str, float]:
        """Compute net sector tilts relative to benchmark."""
        port_sector: dict[str, float] = {}
        bench_sector: dict[str, float] = {}

        for t, w in weights.items():
            sec = sectors.get(t, "Unknown")
            port_sector[sec] = port_sector.get(sec, 0.0) + w

        for t, w in benchmark.items():
            sec = sectors.get(t, "Unknown")
            bench_sector[sec] = bench_sector.get(sec, 0.0) + w

        all_sectors = set(port_sector) | set(bench_sector)
        return {
            sec: port_sector.get(sec, 0.0) - bench_sector.get(sec, 0.0)
            for sec in sorted(all_sectors)
        }
