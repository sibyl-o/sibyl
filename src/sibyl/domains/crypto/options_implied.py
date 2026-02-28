"""Options-implied probability calculator for crypto binary contracts.

Extracts probability estimates from Deribit options chains for comparison
with Kalshi/Polymarket prices.  Three independent methods:

1. Vertical Spread (Moontower): P = spread_price / strike_distance
2. Z-Score:  Z = ln(strike/spot) / (IV × √T), P = Φ(Z) via normal CDF
3. Touch Probability: P(touch) ≈ 2 × |delta|

The key alpha signal is the divergence between options-implied probability
and prediction market price: the options market is deeper and more
informationally efficient.

Usage:
    from sibyl.domains.crypto.options_implied import OptionsImpliedCalculator

    calc = OptionsImpliedCalculator()
    probs = calc.implied_prob(
        spot=60000.0, target=65000.0,
        chain=options_chain, days_to_expiry=7,
    )
    divergence = probs["consensus"] - (kalshi_price / 100)
"""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


def _normal_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc (no scipy)."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


@dataclass
class ImpliedProbResult:
    """Result from options-implied probability calculation."""

    vertical_spread_prob: float | None
    zscore_prob: float | None
    touch_prob: float | None
    american_prob: float | None = None  # BAW American option pricing
    consensus: float = 0.5  # Weighted average of available methods
    n_methods: int = 0    # Number of methods that produced results


class OptionsImpliedCalculator:
    """Calculate options-implied probabilities for binary contracts.

    Consumes option chain data from the Deribit OptionsFetcher and converts
    it into probability estimates comparable to prediction market prices.
    """

    def vertical_spread_prob(
        self,
        chain_summaries: Sequence[Any],
        target_lower: float,
        target_upper: float,
    ) -> float | None:
        """Moontower vertical spread probability.

        P(spot ends between lower and upper) ≈ spread_price / strike_distance

        Uses the cost of a call spread (or put spread) as a direct
        probability proxy. Requires option summaries with mark_price and strike.

        Args:
            chain_summaries: List of OptionSummary objects (from options_fetcher).
            target_lower: Lower strike of the spread.
            target_upper: Upper strike of the spread.

        Returns:
            Probability estimate, or None if suitable strikes not found.
        """
        if not chain_summaries or target_upper <= target_lower:
            return None

        # Find calls nearest to target_lower and target_upper
        calls = [
            s for s in chain_summaries
            if getattr(s, "option_type", "") == "call"
        ]
        if len(calls) < 2:
            return None

        lower_call = self._find_nearest_strike(calls, target_lower)
        upper_call = self._find_nearest_strike(calls, target_upper)

        if lower_call is None or upper_call is None:
            return None
        if lower_call.strike == upper_call.strike:
            return None

        # Spread price = lower call price - upper call price
        # Both mark_price are in BTC terms for Deribit
        spread_price = lower_call.mark_price - upper_call.mark_price
        strike_distance = upper_call.strike - lower_call.strike

        if strike_distance <= 0:
            return None

        # Normalize: mark_price is in BTC, strike is in USD
        # For Deribit: mark_price × underlying_price gives USD value
        underlying = lower_call.underlying_price
        if underlying <= 0:
            return None

        spread_usd = spread_price * underlying
        prob = spread_usd / strike_distance

        return float(max(0.01, min(0.99, prob)))

    def zscore_prob(
        self,
        spot: float,
        target: float,
        iv: float,
        days_to_expiry: int,
    ) -> float | None:
        """Z-score probability using Black-Scholes-style calculation.

        Z = ln(target/spot) / (IV × √(T/365))
        P(spot > target at expiry) = 1 - Φ(Z) = Φ(-Z)

        Args:
            spot: Current spot price.
            target: Target price (strike).
            iv: Annualized implied volatility (as decimal, e.g. 0.60).
            days_to_expiry: Days until contract expiry.

        Returns:
            P(spot > target at expiry), or None if inputs invalid.
        """
        if spot <= 0 or target <= 0 or iv <= 0 or days_to_expiry <= 0:
            return None

        t = days_to_expiry / 365.0
        z = math.log(target / spot) / (iv * math.sqrt(t))

        # P(spot > target) = 1 - Φ(z) = Φ(-z)
        prob = _normal_cdf(-z)
        return max(0.01, min(0.99, prob))

    def touch_prob(
        self,
        delta: float,
    ) -> float | None:
        """Touch probability from option delta.

        P(touch) ≈ 2 × |delta| (from barrier option theory)

        This estimates the probability that the underlying will touch
        the strike level at any point before expiry (not just at expiry).
        Useful as an upper bound on the probability of ending above/below.

        Args:
            delta: Option delta (positive for calls, negative for puts).

        Returns:
            Touch probability, or None if delta invalid.
        """
        if delta is None:
            return None
        p = 2.0 * abs(delta)
        return max(0.01, min(0.99, p))

    def implied_prob(
        self,
        spot: float,
        target: float,
        chain_summaries: Sequence[Any] | None = None,
        iv: float | None = None,
        days_to_expiry: int = 7,
    ) -> ImpliedProbResult:
        """Compute consensus options-implied probability.

        Combines all available methods and returns a weighted average.
        Methods that can't produce results are skipped gracefully.

        Args:
            spot: Current spot price.
            target: Target price for the binary contract.
            chain_summaries: Option summaries (for vertical spread and touch).
            iv: Annualized implied volatility (for Z-score).
            days_to_expiry: Days to contract expiry.

        Returns:
            ImpliedProbResult with per-method and consensus probabilities.
        """
        v_prob: float | None = None
        z_prob: float | None = None
        t_prob: float | None = None

        # Method 1: Vertical spread
        if chain_summaries:
            # Use target ± 5% as spread bounds
            spread_width = target * 0.05
            v_prob = self.vertical_spread_prob(
                chain_summaries,
                target_lower=target - spread_width,
                target_upper=target + spread_width,
            )

        # Method 2: Z-score
        if iv is not None:
            z_prob = self.zscore_prob(spot, target, iv, days_to_expiry)

        # Method 3: Touch probability (find nearest call delta)
        if chain_summaries:
            nearest = self._find_nearest_strike(
                [s for s in chain_summaries if getattr(s, "option_type", "") == "call"],
                target,
            )
            if nearest is not None and nearest.delta is not None:
                t_prob = self.touch_prob(nearest.delta)

        # Method 4: BAW American option approximation
        a_prob: float | None = None
        if iv is not None:
            try:
                from sibyl.domains.crypto.american_pricer import BAWPricer

                baw = BAWPricer()
                tte_years = days_to_expiry / 365.25
                a_prob = baw.implied_probability(
                    S=spot, target=target, T=tte_years, sigma=iv,
                )
            except Exception:
                logger.debug("BAW pricing failed", exc_info=True)

        # Build consensus
        probs: list[tuple[float, float]] = []  # (prob, weight)
        if z_prob is not None:
            probs.append((z_prob, 1.0))     # Z-score is most reliable
        if v_prob is not None:
            probs.append((v_prob, 0.8))     # Vertical spread
        if t_prob is not None:
            probs.append((t_prob, 0.5))     # Touch prob (upper bound)
        if a_prob is not None:
            probs.append((a_prob, 0.6))     # American option (BAW)

        n_methods = len(probs)
        if n_methods == 0:
            consensus = 0.5  # No data → uninformative
        else:
            total_weight = sum(w for _, w in probs)
            consensus = sum(p * w for p, w in probs) / total_weight

        return ImpliedProbResult(
            vertical_spread_prob=v_prob,
            zscore_prob=z_prob,
            touch_prob=t_prob,
            american_prob=a_prob,
            consensus=max(0.01, min(0.99, consensus)),
            n_methods=n_methods,
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _find_nearest_strike(
        summaries: Sequence[Any],
        target_strike: float,
    ) -> Any | None:
        """Find the option summary with strike nearest to target."""
        if not summaries:
            return None
        return min(
            summaries,
            key=lambda s: abs(getattr(s, "strike", 0) - target_strike),
        )
