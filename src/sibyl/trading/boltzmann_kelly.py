"""Boltzmann wealth-adjusted Kelly criterion.

Adjusts the standard Kelly fraction based on the wealth distribution of
market participants, estimated from observed PnL history.  Heavier tails
in the return distribution (lower Hill tail exponent) imply a more
concentrated wealth distribution, which makes the standard Kelly
dangerously aggressive.

The adjustment uses a Boltzmann-style exponential discount:

    adjusted = kelly * exp(-temperature / tail_index)

where ``tail_index`` is the Hill estimator of the Pareto tail exponent.
Higher ``temperature`` or lower ``tail_index`` (heavier tails) produce
more conservative sizing.

References
----------
- Hill, B.M. (1975). "A Simple General Approach to Inference About the
  Tail of a Distribution." *Annals of Statistics* 3(5):1163-1174.
- Kelly, J.L. (1956). "A New Interpretation of Information Rate."
  *Bell System Technical Journal* 35(4):917-926.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BoltzmannKellyConfig:
    """Configuration for :class:`BoltzmannKellyCalculator`."""

    base_kelly_cap: float = 0.25
    temperature: float = 1.0
    wealth_lookback: int = 100
    min_trades: int = 20
    tail_adjustment: bool = True


@dataclass
class BoltzmannKellyResult:
    """Output of :meth:`BoltzmannKellyCalculator.compute`."""

    kelly_fraction: float
    adjusted_fraction: float
    temperature: float
    wealth_entropy: float
    tail_index: float


class BoltzmannKellyCalculator:
    """Kelly sizing with Boltzmann wealth-distribution adjustment.

    Parameters
    ----------
    config : BoltzmannKellyConfig | None
        Tunables.  ``None`` uses sensible defaults.
    """

    def __init__(self, config: BoltzmannKellyConfig | None = None) -> None:
        self._config = config or BoltzmannKellyConfig()

    # -- Public interface ---------------------------------------------------

    def compute(
        self,
        edge: float,
        cost: float,
        pnl_history: np.ndarray,
    ) -> BoltzmannKellyResult:
        """Full computation: Kelly fraction with optional Boltzmann adjustment.

        Parameters
        ----------
        edge : float
            Predicted edge (model_prob - market_prob), in [0, 1] range.
        cost : float
            Market implied price / probability, in (0, 1) range.
            For prediction markets, this is the contract price as a
            fraction (e.g. 0.50 for a 50-cent contract).
        pnl_history : np.ndarray
            Array of realised PnL values (raw, not cumulative).

        Returns
        -------
        BoltzmannKellyResult
            Contains both the raw and adjusted Kelly fractions, plus
            diagnostic statistics.
        """
        kelly = self.kelly_fraction(edge, cost)

        # Not enough history for tail estimation
        if (
            not self._config.tail_adjustment
            or len(pnl_history) < self._config.min_trades
        ):
            return BoltzmannKellyResult(
                kelly_fraction=kelly,
                adjusted_fraction=kelly,
                temperature=self._config.temperature,
                wealth_entropy=0.0,
                tail_index=0.0,
            )

        # Use the most recent observations up to lookback
        lookback = self._config.wealth_lookback
        recent = pnl_history[-lookback:]

        tail = self.estimate_tail_index(recent)
        entropy = self.wealth_entropy(recent)
        adjusted = self.boltzmann_adjustment(
            kelly,
            self._config.temperature,
            tail,
        )

        return BoltzmannKellyResult(
            kelly_fraction=kelly,
            adjusted_fraction=adjusted,
            temperature=self._config.temperature,
            wealth_entropy=entropy,
            tail_index=tail,
        )

    def kelly_fraction(self, edge: float, cost: float) -> float:
        """Prediction-market Kelly fraction, capped at ``base_kelly_cap``.

        For binary prediction markets where prices are probabilities:
            Kelly = (p - c) / (1 - c) = edge / (1 - cost)

        where p = model probability, c = market price (cost), and
        edge = p - c.  Negative or zero edge returns 0.
        """
        if edge <= 0.0 or cost <= 0.0 or cost >= 1.0:
            return 0.0
        raw = edge / (1.0 - cost)
        return min(raw, self._config.base_kelly_cap)

    def boltzmann_adjustment(
        self,
        kelly: float,
        temperature: float,
        tail_index: float,
    ) -> float:
        """Apply Boltzmann exponential discount based on tail heaviness.

        adjusted = kelly * exp(-temperature / tail_index)

        Heavy tails (low ``tail_index``) produce a large negative exponent,
        yielding a more conservative fraction.
        """
        if kelly <= 0.0:
            return 0.0
        if tail_index <= 0.0:
            # Degenerate tail estimate -- be maximally conservative
            return 0.0
        discount = math.exp(-temperature / tail_index)
        return kelly * discount

    def estimate_tail_index(self, returns: np.ndarray) -> float:
        """Hill estimator for the Pareto tail exponent.

        Uses the top k = max(2, floor(sqrt(n))) order statistics of the
        absolute returns.

        Parameters
        ----------
        returns : np.ndarray
            Array of PnL observations.

        Returns
        -------
        float
            Estimated tail exponent alpha.  Lower values indicate heavier
            tails.  Returns ``float('inf')`` when estimation is not possible
            (e.g. all observations are identical).
        """
        abs_returns = np.abs(returns)

        # Need at least 2 observations for Hill estimator
        n = len(abs_returns)
        if n < 2:
            return float("inf")

        k = max(2, int(math.floor(math.sqrt(n))))

        # Sort descending and take top k+1 (we need x_k as the threshold)
        sorted_desc = np.sort(abs_returns)[::-1]

        # x_k is the (k+1)-th largest value (0-indexed: index k)
        # But we only have n values, so cap k
        k = min(k, n - 1)
        x_k = sorted_desc[k]

        if x_k <= 0.0:
            return float("inf")

        # Hill estimator: alpha = k / sum(log(x_i / x_k)) for i=0..k-1
        top_k = sorted_desc[:k]
        log_ratios = np.log(top_k / x_k)
        sum_log = float(np.sum(log_ratios))

        if sum_log <= 0.0:
            return float("inf")

        alpha = k / sum_log
        return max(alpha, 0.01)  # Floor to avoid numerical issues

    def wealth_entropy(self, returns: np.ndarray) -> float:
        """Shannon entropy of the empirical wealth distribution.

        Converts PnL returns to cumulative wealth levels, normalises them
        into a probability distribution, and computes -sum(p * log(p)).

        Parameters
        ----------
        returns : np.ndarray
            Array of PnL observations.

        Returns
        -------
        float
            Shannon entropy (nats).  Higher entropy indicates a more
            dispersed wealth distribution.  Returns 0.0 when computation
            is not possible.
        """
        if len(returns) < 1:
            return 0.0

        # Build cumulative wealth trajectory (start at 1.0)
        cumulative = np.cumsum(returns)
        wealth = 1.0 + cumulative

        # Shift so all values are positive (minimum wealth becomes epsilon)
        min_w = float(np.min(wealth))
        if min_w <= 0:
            wealth = wealth - min_w + 1e-8

        # Normalise into a probability distribution
        total = float(np.sum(wealth))
        if total <= 0.0:
            return 0.0

        p = wealth / total

        # Remove zero entries to avoid log(0)
        p = p[p > 0]
        if len(p) == 0:
            return 0.0

        entropy = -float(np.sum(p * np.log(p)))
        return max(entropy, 0.0)
