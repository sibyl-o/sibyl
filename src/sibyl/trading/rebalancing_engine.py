"""Dynamic cross-domain portfolio rebalancing engine.

Monitors per-domain performance metrics (Sharpe ratio, cross-domain
correlation, drawdown) and triggers rebalancing when significant shifts
are detected.  Delegates weight computation to :class:`BlackLittermanAllocator`
and provides a gradual phase-in schedule to avoid market impact.

Usage::

    from sibyl.trading.rebalancing_engine import RebalancingEngine, RebalancingConfig

    engine = RebalancingEngine(
        config=RebalancingConfig(frequency_trades=500),
        allocator=allocator,   # BlackLittermanAllocator
    )

    # In the trading loop:
    engine.record_domain_return("crypto", 0.02)
    engine.record_domain_return("nfl", -0.01)

    if engine.should_rebalance():
        new_weights = engine.compute_new_weights()
        schedule = engine.phase_in_weights(old_weights, new_weights)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class RebalancingConfig:
    """Configuration for the rebalancing engine.

    Attributes:
        enabled: Master switch (default off for safety).
        frequency_trades: Minimum trades between rebalances.
        sharpe_threshold: Rebalance when any domain Sharpe shifts by this much.
        corr_threshold: Rebalance when cross-domain correlation shifts by this.
        phase_in_trades: Number of trades to linearly transition weights.
        min_cost_benefit_ratio: Only rebalance if expected benefit/cost >= this.
        lookback_window: Rolling window for metric computation.
        min_observations: Minimum returns before computing metrics.
        max_weight: Maximum weight any single domain can receive.
        min_weight: Minimum weight any domain must retain.
    """

    enabled: bool = False
    frequency_trades: int = 500
    sharpe_threshold: float = 0.20
    corr_threshold: float = 0.30
    phase_in_trades: int = 50
    min_cost_benefit_ratio: float = 2.0
    lookback_window: int = 100
    min_observations: int = 20
    max_weight: float = 0.60
    min_weight: float = 0.05

    def __post_init__(self) -> None:
        if self.frequency_trades < 1:
            raise ValueError(
                f"frequency_trades must be >= 1, got {self.frequency_trades}"
            )
        if not (0 < self.sharpe_threshold <= 1.0):
            raise ValueError(
                f"sharpe_threshold must be in (0, 1.0], got {self.sharpe_threshold}"
            )
        if not (0 < self.corr_threshold <= 1.0):
            raise ValueError(
                f"corr_threshold must be in (0, 1.0], got {self.corr_threshold}"
            )
        if self.phase_in_trades < 1:
            raise ValueError(
                f"phase_in_trades must be >= 1, got {self.phase_in_trades}"
            )
        if not (0 < self.max_weight <= 1.0):
            raise ValueError(
                f"max_weight must be in (0, 1.0], got {self.max_weight}"
            )
        if not (0 <= self.min_weight < self.max_weight):
            raise ValueError(
                f"min_weight must be in [0, max_weight), got {self.min_weight}"
            )


# ---------------------------------------------------------------------------
# Rolling metrics
# ---------------------------------------------------------------------------


class RollingMetrics:
    """Per-domain rolling performance tracker.

    Maintains a deque of recent returns per domain and computes
    Sharpe ratios and cross-domain correlations on demand.
    """

    def __init__(self, domains: list[str], window: int = 100) -> None:
        self._domains = list(domains)
        self._window = window
        self._returns: dict[str, deque[float]] = {
            d: deque(maxlen=window) for d in domains
        }

    def record(self, domain: str, return_pct: float) -> None:
        """Record a return observation for a domain."""
        if domain not in self._returns:
            self._returns[domain] = deque(maxlen=self._window)
        if not math.isnan(return_pct):
            self._returns[domain].append(return_pct)

    def sharpe(self, domain: str) -> float | None:
        """Compute annualised Sharpe ratio for a domain.

        Returns None if insufficient data (< 5 observations).
        Assumes returns are per-trade (not per-day).
        """
        rets = self._returns.get(domain)
        if rets is None or len(rets) < 5:
            return None
        arr = np.array(rets)
        mu = np.mean(arr)
        sigma = np.std(arr, ddof=1)
        if sigma < 1e-12:
            return 0.0
        return float(mu / sigma)

    def sharpe_dict(self) -> dict[str, float]:
        """Compute Sharpe for all domains (0.0 if unavailable)."""
        return {d: (self.sharpe(d) or 0.0) for d in self._domains}

    def correlation_matrix(self) -> np.ndarray | None:
        """Compute cross-domain correlation matrix.

        Returns None if any domain has fewer than 5 observations.
        Truncates to the shortest domain's length for alignment.
        """
        min_len = min(
            (len(self._returns[d]) for d in self._domains),
            default=0,
        )
        if min_len < 5:
            return None

        data = np.column_stack([
            np.array(list(self._returns[d]))[-min_len:]
            for d in self._domains
        ])
        return np.corrcoef(data, rowvar=False)  # type: ignore[no-any-return]

    def mean_abs_correlation(self) -> float | None:
        """Mean absolute off-diagonal correlation."""
        corr = self.correlation_matrix()
        if corr is None:
            return None
        n = corr.shape[0]
        if n < 2:
            return 0.0
        mask = ~np.eye(n, dtype=bool)
        return float(np.mean(np.abs(corr[mask])))

    def n_observations(self, domain: str) -> int:
        """Number of returns recorded for a domain."""
        return len(self._returns.get(domain, []))

    @property
    def domains(self) -> list[str]:
        """Tracked domains."""
        return list(self._domains)


# ---------------------------------------------------------------------------
# Rebalancing engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RebalanceDecision:
    """Result of a rebalance check.

    Attributes:
        should_rebalance: Whether a rebalance is warranted.
        reason: Human-readable trigger description.
        old_weights: Current weights.
        new_weights: Proposed new weights (None if no rebalance).
    """

    should_rebalance: bool
    reason: str
    old_weights: dict[str, float]
    new_weights: dict[str, float] | None = None


class RebalancingEngine:
    """Online cross-domain capital rebalancing.

    Tracks per-domain returns, computes rolling Sharpe and correlation,
    and triggers rebalancing when significant shifts are detected.
    """

    def __init__(
        self,
        config: RebalancingConfig | None = None,
        allocator: object | None = None,
        domains: list[str] | None = None,
    ) -> None:
        """
        Args:
            config: Rebalancing configuration.
            allocator: BlackLittermanAllocator (duck-typed to avoid import).
            domains: List of domain names. If None, uses allocator's domains.
        """
        self._config = config or RebalancingConfig()

        # Resolve domains
        if domains is not None:
            self._domains = list(domains)
        elif allocator is not None and hasattr(allocator, "domains"):
            self._domains = list(allocator.domains)  # type: ignore[union-attr]
        else:
            self._domains = []

        self._allocator = allocator
        self._metrics = RollingMetrics(
            self._domains,
            window=self._config.lookback_window,
        )

        # Current weights (equal-weight default)
        n = max(len(self._domains), 1)
        self._weights: dict[str, float] = {
            d: 1.0 / n for d in self._domains
        }

        # Tracking
        self._trades_since_rebalance = 0
        self._last_sharpe: dict[str, float] = {}
        self._last_corr: float | None = None

        # Phase-in state
        self._phase_schedule: list[dict[str, float]] | None = None
        self._phase_step: int = 0

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def record_domain_return(self, domain: str, return_pct: float) -> None:
        """Record a return for a domain and increment trade counter."""
        self._metrics.record(domain, return_pct)
        self._trades_since_rebalance += 1

    def should_rebalance(self) -> bool:
        """Check if rebalancing is warranted.

        Triggers:
            1. Sharpe shift > sharpe_threshold for any domain.
            2. Correlation shift > corr_threshold.
            3. Time-based: trades_since >= frequency_trades.
        """
        if not self._config.enabled:
            return False

        if len(self._domains) < 2:
            return False

        # Minimum observations check
        for d in self._domains:
            if self._metrics.n_observations(d) < self._config.min_observations:
                return False

        # Time-based trigger
        if self._trades_since_rebalance >= self._config.frequency_trades:
            return True

        # Sharpe shift trigger
        current_sharpe = self._metrics.sharpe_dict()
        if self._last_sharpe:
            for d in self._domains:
                old = self._last_sharpe.get(d, 0.0)
                new = current_sharpe.get(d, 0.0)
                if abs(new - old) > self._config.sharpe_threshold:
                    return True

        # Correlation shift trigger
        current_corr = self._metrics.mean_abs_correlation()
        if current_corr is not None and self._last_corr is not None:
            if abs(current_corr - self._last_corr) > self._config.corr_threshold:
                return True

        return False

    def compute_new_weights(self) -> dict[str, float]:
        """Compute optimal weights via the allocator (or equal-weight fallback).

        Also updates internal state: snapshots current Sharpe/correlation,
        resets trade counter.
        """
        # Snapshot current metrics as baseline for future shift detection
        self._last_sharpe = self._metrics.sharpe_dict()
        self._last_corr = self._metrics.mean_abs_correlation()
        self._trades_since_rebalance = 0

        # Delegate to allocator if available
        if self._allocator is not None and hasattr(self._allocator, "allocate"):
            try:
                result = self._allocator.allocate()  # type: ignore[union-attr]
                if hasattr(result, "weights") and result.weights:
                    raw = result.weights
                    constrained = self._constrain_weights(raw)
                    return constrained
            except Exception:
                logger.debug("Allocator failed, using equal weights", exc_info=True)

        # Fallback: equal weight
        n = len(self._domains)
        return {d: 1.0 / n for d in self._domains}

    def rebalance(self) -> RebalanceDecision:
        """Full rebalance check + weight computation.

        Returns a RebalanceDecision with the trigger reason and new weights.
        """
        if not self.should_rebalance():
            return RebalanceDecision(
                should_rebalance=False,
                reason="no_trigger",
                old_weights=dict(self._weights),
            )

        # Determine reason
        reason = self._determine_reason()
        new_weights = self.compute_new_weights()

        decision = RebalanceDecision(
            should_rebalance=True,
            reason=reason,
            old_weights=dict(self._weights),
            new_weights=new_weights,
        )

        # Apply and generate phase-in schedule
        self._phase_schedule = self.phase_in_weights(
            self._weights, new_weights, self._config.phase_in_trades
        )
        self._phase_step = 0

        return decision

    def next_phase_weights(self) -> dict[str, float] | None:
        """Return the next step in the phase-in schedule.

        Returns None if no active phase-in or all steps exhausted.
        Call after each trade during the phase-in period.
        """
        if self._phase_schedule is None:
            return None
        if self._phase_step >= len(self._phase_schedule):
            # Phase-in complete — apply final weights
            if self._phase_schedule:
                self._weights = dict(self._phase_schedule[-1])
            self._phase_schedule = None
            return None

        step_weights = self._phase_schedule[self._phase_step]
        self._phase_step += 1
        self._weights = dict(step_weights)
        return step_weights

    @property
    def current_weights(self) -> dict[str, float]:
        """Current portfolio weights."""
        return dict(self._weights)

    @property
    def config(self) -> RebalancingConfig:
        """Current configuration."""
        return self._config

    @property
    def metrics(self) -> RollingMetrics:
        """Access to rolling metrics (for monitoring/diagnostics)."""
        return self._metrics

    @property
    def trades_since_rebalance(self) -> int:
        """Trades since last rebalance."""
        return self._trades_since_rebalance

    @property
    def phase_in_active(self) -> bool:
        """Whether a phase-in schedule is currently active."""
        return self._phase_schedule is not None

    def reset(self) -> None:
        """Clear all state."""
        n = max(len(self._domains), 1)
        self._weights = {d: 1.0 / n for d in self._domains}
        self._metrics = RollingMetrics(
            self._domains,
            window=self._config.lookback_window,
        )
        self._trades_since_rebalance = 0
        self._last_sharpe = {}
        self._last_corr = None
        self._phase_schedule = None
        self._phase_step = 0

    # ------------------------------------------------------------------
    # Phase-in schedule
    # ------------------------------------------------------------------

    @staticmethod
    def phase_in_weights(
        old: dict[str, float],
        new: dict[str, float],
        n_steps: int = 50,
    ) -> list[dict[str, float]]:
        """Generate a linear phase-in schedule from old to new weights.

        Args:
            old: Starting weights.
            new: Target weights.
            n_steps: Number of intermediate steps.

        Returns:
            List of n_steps weight dicts, linearly interpolated.
        """
        if n_steps < 1:
            return [dict(new)]

        domains = sorted(set(old) | set(new))
        schedule: list[dict[str, float]] = []

        for step in range(1, n_steps + 1):
            alpha = step / n_steps
            interpolated = {}
            for d in domains:
                w_old = old.get(d, 0.0)
                w_new = new.get(d, 0.0)
                interpolated[d] = w_old + alpha * (w_new - w_old)
            schedule.append(interpolated)

        return schedule

    # ------------------------------------------------------------------
    # Cost estimation
    # ------------------------------------------------------------------

    @staticmethod
    def estimate_rebalance_cost(
        old_weights: dict[str, float],
        new_weights: dict[str, float],
        cost_per_unit: float = 0.001,
    ) -> float:
        """Estimate the transaction cost of rebalancing.

        Simple model: cost = sum(|w_new - w_old|) * cost_per_unit.

        Args:
            old_weights: Current allocation.
            new_weights: Target allocation.
            cost_per_unit: Cost per unit of weight turnover (default 10 bps).

        Returns:
            Estimated cost as a fraction of portfolio.
        """
        domains = sorted(set(old_weights) | set(new_weights))
        turnover = sum(
            abs(new_weights.get(d, 0.0) - old_weights.get(d, 0.0))
            for d in domains
        )
        return turnover * cost_per_unit

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _determine_reason(self) -> str:
        """Determine which trigger fired (for logging)."""
        if self._trades_since_rebalance >= self._config.frequency_trades:
            return "frequency"

        current_sharpe = self._metrics.sharpe_dict()
        if self._last_sharpe:
            for d in self._domains:
                old = self._last_sharpe.get(d, 0.0)
                new = current_sharpe.get(d, 0.0)
                if abs(new - old) > self._config.sharpe_threshold:
                    return f"sharpe_shift:{d}"

        current_corr = self._metrics.mean_abs_correlation()
        if current_corr is not None and self._last_corr is not None:
            if abs(current_corr - self._last_corr) > self._config.corr_threshold:
                return "correlation_shift"

        return "unknown"

    def _constrain_weights(self, weights: dict[str, float]) -> dict[str, float]:
        """Clip weights to [min_weight, max_weight] and re-normalize.

        Uses iterative projection: fix capped domains, redistribute
        excess to uncapped domains, repeat until convergence.
        """
        result = dict(weights)
        max_w = self._config.max_weight
        min_w = self._config.min_weight

        # Iterative projection (converges in <= n iterations)
        for _ in range(len(result) + 1):
            total = sum(result.values())
            if total <= 0:
                n = len(result)
                return {d: 1.0 / n for d in result}

            # Normalize to sum to 1
            result = {d: w / total for d, w in result.items()}

            # Clip and check if any constraint was violated
            capped = {}
            free = {}
            for d, w in result.items():
                if w > max_w:
                    capped[d] = max_w
                elif w < min_w:
                    capped[d] = min_w
                else:
                    free[d] = w

            if not capped:
                break  # All within bounds

            # Redistribute capped excess/deficit to free domains
            capped_total = sum(capped.values())
            free_budget = 1.0 - capped_total
            free_total = sum(free.values())

            if free_total > 0 and free:
                scale = free_budget / free_total
                for d in free:
                    free[d] *= scale

            result = {**capped, **free}

        return result
