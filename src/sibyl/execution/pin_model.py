"""Probability of Informed Trading (PIN) model.

Implements the Easley, Kiefer, O'Hara & Paperman (1996) PIN model,
which estimates the probability that a trade is informed from aggregate
buy/sell trade count data.

The model assumes a mixed Poisson process for trade arrivals:

- With probability α, an information event occurs.
  - With probability δ, the news is bad → informed sellers arrive at rate μ.
  - With probability (1-δ), the news is good → informed buyers arrive at rate μ.
- Uninformed buyers arrive at rate εb, uninformed sellers at rate εs.

The PIN statistic summarizes the fraction of trades that are informed:

    PIN = α·μ / (α·μ + εb + εs)

High PIN indicates toxic flow: informed traders are picking off stale quotes.

Usage::

    model = PINModel(PINModelConfig(n_periods=50))
    for buys, sells in daily_counts:
        model.add_period(buys, sells)
    result = model.estimate()
    if result is not None:
        print(f"PIN: {result.pin:.3f}")

References:
    Easley, D., Kiefer, N.M., O'Hara, M. & Paperman, J.B. (1996).
    "Liquidity, Information, and Infrequently Traded Stocks."
    Journal of Finance, 51(4), 1405-1436.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class PINModelConfig:
    """Configuration for PIN estimation."""

    n_periods: int = 50  # rolling window of trade-count periods
    min_periods: int = 10  # minimum periods before estimation
    max_iter: int = 200  # EM algorithm iterations
    tol: float = 1e-6  # convergence tolerance for EM

    def __post_init__(self) -> None:
        if self.n_periods < 5:
            raise ValueError(f"n_periods must be >= 5, got {self.n_periods}")
        if self.min_periods < 3:
            raise ValueError(f"min_periods must be >= 3, got {self.min_periods}")
        if self.max_iter < 1:
            raise ValueError(f"max_iter must be >= 1, got {self.max_iter}")


@dataclass(frozen=True, slots=True)
class PINResult:
    """Result of PIN model estimation.

    Attributes:
        alpha: Probability of an information event.
        delta: Probability of bad news given an information event.
        mu: Informed trader arrival rate.
        epsilon_b: Uninformed buyer arrival rate.
        epsilon_s: Uninformed seller arrival rate.
        pin: Probability of informed trading.
        n_periods: Number of periods used in estimation.
        converged: Whether the EM algorithm converged.
    """

    alpha: float
    delta: float
    mu: float
    epsilon_b: float
    epsilon_s: float
    pin: float
    n_periods: int
    converged: bool

    @property
    def is_valid(self) -> bool:
        """Check parameter validity."""
        return (
            0.0 <= self.alpha <= 1.0
            and 0.0 <= self.delta <= 1.0
            and self.mu >= 0.0
            and self.epsilon_b >= 0.0
            and self.epsilon_s >= 0.0
            and 0.0 <= self.pin <= 1.0
        )


@dataclass(frozen=True, slots=True)
class TradePeriod:
    """Buy and sell counts for a single time period."""

    buys: int
    sells: int


class PINModel:
    """Easley-O'Hara PIN model with EM estimation.

    Maintains a rolling window of (buys, sells) trade count periods
    and estimates the 5-parameter PIN model via Expectation-Maximization.
    """

    def __init__(self, config: PINModelConfig | None = None) -> None:
        self._config = config or PINModelConfig()
        self._buffer: deque[TradePeriod] = deque(
            maxlen=self._config.n_periods,
        )

    @property
    def n_periods(self) -> int:
        """Number of periods in the buffer."""
        return len(self._buffer)

    def add_period(self, buys: int, sells: int) -> None:
        """Add a trade-count observation for one time period.

        Args:
            buys: Number of buyer-initiated trades.
            sells: Number of seller-initiated trades.
        """
        if buys < 0 or sells < 0:
            raise ValueError(f"Trade counts must be non-negative: buys={buys}, sells={sells}")
        self._buffer.append(TradePeriod(buys=buys, sells=sells))

    def estimate(self) -> PINResult | None:
        """Estimate PIN model parameters via EM algorithm.

        Returns:
            PINResult with estimated parameters, or None if insufficient data.
        """
        if len(self._buffer) < self._config.min_periods:
            return None

        periods = list(self._buffer)
        buys = np.array([p.buys for p in periods], dtype=np.float64)
        sells = np.array([p.sells for p in periods], dtype=np.float64)

        # Initialize parameters from data moments
        mean_buys = float(np.mean(buys))
        mean_sells = float(np.mean(sells))

        # Guard against zero-trade periods
        if mean_buys + mean_sells < 1e-10:
            return None

        # Initial estimates (Easley-O'Hara moment-based)
        alpha = 0.5
        delta = 0.5
        # mu should be meaningfully large relative to uninformed rates
        mu = max(1.0, (mean_buys + mean_sells) * 0.3)
        epsilon_b = max(0.5, mean_buys * 0.7)
        epsilon_s = max(0.5, mean_sells * 0.7)

        converged = False
        prev_ll = -np.inf

        for _ in range(self._config.max_iter):
            # E-step: compute posterior probabilities of each regime
            # for each period
            ll_no_event = _poisson_ll(buys, epsilon_b) + _poisson_ll(sells, epsilon_s)
            ll_good_news = _poisson_ll(buys, epsilon_b + mu) + _poisson_ll(sells, epsilon_s)
            ll_bad_news = _poisson_ll(buys, epsilon_b) + _poisson_ll(sells, epsilon_s + mu)

            # Log-space mixture weights
            log_w_no = math.log(max(1 - alpha, 1e-300)) + ll_no_event
            log_w_good = math.log(max(alpha * (1 - delta), 1e-300)) + ll_good_news
            log_w_bad = math.log(max(alpha * delta, 1e-300)) + ll_bad_news

            # Log-sum-exp for numerical stability
            log_max = np.maximum(np.maximum(log_w_no, log_w_good), log_w_bad)
            log_sum = log_max + np.log(
                np.exp(log_w_no - log_max)
                + np.exp(log_w_good - log_max)
                + np.exp(log_w_bad - log_max),
            )

            # Posterior probabilities
            p_no = np.exp(log_w_no - log_sum)
            p_good = np.exp(log_w_good - log_sum)
            p_bad = np.exp(log_w_bad - log_sum)

            # Check log-likelihood convergence
            current_ll = float(np.sum(log_sum))
            if abs(current_ll - prev_ll) < self._config.tol:
                converged = True
                break
            prev_ll = current_ll

            # M-step: update parameters from sufficient statistics
            n = len(periods)
            sum_p_event = float(np.sum(p_good + p_bad))
            sum_p_bad = float(np.sum(p_bad))

            alpha = max(1e-6, min(1 - 1e-6, sum_p_event / n))
            delta = max(1e-6, min(1 - 1e-6, sum_p_bad / max(sum_p_event, 1e-10)))

            # Arrival rates (standard Easley-O'Hara M-step)
            # epsilon_b = weighted mean buys on no-event days
            # epsilon_s = weighted mean sells on no-event days
            # mu = excess arrivals on event days
            sum_p_no = float(np.sum(p_no))

            # Uninformed rates: expected arrivals on no-event days
            epsilon_b = max(1e-6, float(np.sum(p_no * buys)) / max(sum_p_no, 1e-10))
            epsilon_s = max(1e-6, float(np.sum(p_no * sells)) / max(sum_p_no, 1e-10))

            # Informed rate: excess buys on good-news days + excess sells on bad-news days
            # Clamp per-period excess to non-negative before aggregation to
            # prevent negative sums from collapsing mu toward zero.
            excess_buys = float(np.sum(p_good * np.maximum(buys - epsilon_b, 0.0)))
            excess_sells = float(np.sum(p_bad * np.maximum(sells - epsilon_s, 0.0)))
            mu = max(1e-6, (excess_buys + excess_sells) / max(sum_p_event, 1e-10))

        # Compute PIN
        denom = alpha * mu + epsilon_b + epsilon_s
        pin = (alpha * mu / denom) if denom > 0 else 0.0

        return PINResult(
            alpha=alpha,
            delta=delta,
            mu=mu,
            epsilon_b=epsilon_b,
            epsilon_s=epsilon_s,
            pin=max(0.0, min(1.0, pin)),
            n_periods=len(periods),
            converged=converged,
        )

    def reset(self) -> None:
        """Clear the observation buffer."""
        self._buffer.clear()


def _poisson_ll(counts: np.ndarray, rate: float) -> np.ndarray:
    """Compute Poisson log-likelihood for each observation.

    Uses formulation: k*log(λ) - λ - log(k!)
    with math.lgamma for log(k!).
    """
    safe_rate = max(rate, 1e-300)
    log_rate = math.log(safe_rate)
    # k * log(λ) - λ - lgamma(k+1)
    log_factorial = np.array([math.lgamma(c + 1) for c in counts])
    return counts * log_rate - safe_rate - log_factorial  # type: ignore[no-any-return]
