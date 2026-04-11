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
    bem: float | None = None  # Binary expected move probability
    breeden_litz: float | None = None  # Breeden-Litzenberger PDF probability
    disagreement_std: float = 0.0  # Standard deviation across methods
    consensus: float = 0.5  # Weighted average of available methods
    n_methods: int = 0  # Number of methods that produced results


class OptionsImpliedCalculator:
    """Calculate options-implied probabilities for binary contracts.

    Consumes option chain data from the Deribit OptionsFetcher and converts
    it into probability estimates comparable to prediction market prices.

    Args:
        use_trading_days: If True, use 252 trading days / 6.5h per day
            for annualization (appropriate for equities options).
            Default False uses 365 calendar days (appropriate for 24/7
            crypto markets).
    """

    def __init__(
        self,
        *,
        use_trading_days: bool = False,
        risk_free_rate: float = 0.045,
    ) -> None:
        self._use_trading_days = use_trading_days
        self._days_per_year = 252.0 if use_trading_days else 365.0
        # 252 days × 6.5h = 1638h  vs  365 days × 24h = 8760h
        self._hours_per_year = 1638.0 if use_trading_days else 8760.0
        self._r = risk_free_rate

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
        calls = [s for s in chain_summaries if getattr(s, "option_type", "") == "call"]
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

        t = days_to_expiry / self._days_per_year

        # Black-Scholes d2 with Itô drift correction.
        # d2 = [ln(S/K) + (r - 0.5σ²)T] / (σ√T)
        # The (r - 0.5σ²)T term is the risk-neutral drift — omitting it
        # introduces systematic bias (~1-2 cents on typical Kalshi contracts).
        sqrt_t = math.sqrt(t)
        d2 = (math.log(spot / target) + (self._r - 0.5 * iv**2) * t) / (iv * sqrt_t)

        # P(spot > target) = N(d2)
        prob = _normal_cdf(d2)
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

    def _binary_expected_move(
        self,
        spot: float,
        strike: float,
        expiry_hours: float,
        iv: float,
    ) -> float | None:
        """Binary Expected Move — N(d2) with event-scaled volatility.

        For short-duration events, scales vol by sqrt(hours/8760) instead of
        sqrt(days/365) for more accurate intraday probability estimates.

        Args:
            spot: Current spot price.
            strike: Target strike price.
            expiry_hours: Hours to event/expiry.
            iv: Annualized implied volatility (decimal, e.g. 0.60).

        Returns:
            P(spot > strike at expiry), or None if inputs invalid.
        """
        if spot <= 0 or strike <= 0 or expiry_hours <= 0 or iv <= 0:
            return None

        T = expiry_hours / self._hours_per_year
        sigma_event = iv * math.sqrt(T)
        if sigma_event <= 0:
            return None

        # TODO: Accept risk-free rate as parameter once a yield source is wired in.
        r = 0.0
        log_ratio = math.log(spot / strike)
        d2 = (log_ratio + (r - 0.5 * iv * iv) * T) / sigma_event

        prob = _normal_cdf(d2)
        return max(0.01, min(0.99, prob))

    def _breeden_litzenberger(
        self,
        strikes: list[float],
        call_prices: list[float],
        spot: float,
        rate: float,
        tau: float,
    ) -> float | None:
        """Risk-neutral probability via Breeden-Litzenberger (1978).

        Extracts the risk-neutral PDF from the second derivative of call prices
        with respect to strike: pdf(K) = e^(rT) * d²C/dK².
        Integrates to get P(S > K) = 1 - CDF(K).

        Requires >=3 strikes with monotonically decreasing call prices.

        Args:
            strikes: Sorted strike prices (ascending).
            call_prices: Corresponding call prices (monotone decreasing).
            spot: Current spot price.
            rate: Risk-free rate.
            tau: Time to expiry in years.

        Returns:
            P(spot > last strike), or None if data insufficient.
        """
        if len(strikes) < 3 or len(strikes) != len(call_prices):
            return None
        if tau <= 0:
            return None

        # Check monotonicity: call prices should decrease (or be equal for
        # deep OTM options) with increasing strike.
        for i in range(1, len(call_prices)):
            if call_prices[i] > call_prices[i - 1]:
                return None

        discount_factor = math.exp(rate * tau)

        # Compute PDF via central differences and integrate for CDF
        cdf = 0.0
        for i in range(1, len(strikes) - 1):
            dk = (strikes[i + 1] - strikes[i - 1]) / 2.0
            if dk <= 0:
                return None
            d2c = call_prices[i + 1] - 2.0 * call_prices[i] + call_prices[i - 1]
            dK_sq = ((strikes[i + 1] - strikes[i - 1]) / 2.0) ** 2
            if dK_sq <= 0:
                return None
            pdf_k = discount_factor * d2c / dK_sq
            if pdf_k < 0:
                pdf_k = 0.0  # Clamp numerical artifacts
            cdf += pdf_k * dk

        prob = max(0.0, min(1.0, 1.0 - cdf))
        if prob <= 0:
            return None
        return max(0.01, min(0.99, prob))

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
                tte_years = days_to_expiry / self._days_per_year
                a_prob = baw.implied_probability(
                    S=spot,
                    target=target,
                    T=tte_years,
                    sigma=iv,
                )
            except Exception:
                logger.debug("BAW pricing failed", exc_info=True)

        # Method 5: Binary Expected Move
        bem_prob: float | None = None
        if iv is not None:
            expiry_hours = days_to_expiry * 24.0
            bem_prob = self._binary_expected_move(spot, target, expiry_hours, iv)

        # Method 6: Breeden-Litzenberger (opt-in, requires explicit call)
        bl_prob: float | None = None

        # Build consensus
        probs: list[tuple[float, float]] = []  # (prob, weight)
        if z_prob is not None:
            probs.append((z_prob, 1.0))  # Z-score is most reliable
        if v_prob is not None:
            probs.append((v_prob, 0.8))  # Vertical spread
        if t_prob is not None:
            probs.append((t_prob, 0.5))  # Touch prob (upper bound)
        if a_prob is not None:
            probs.append((a_prob, 0.6))  # American option (BAW)
        if bem_prob is not None:
            probs.append((bem_prob, 0.7))  # Binary expected move

        n_methods = len(probs)
        disagreement = 0.0
        if n_methods == 0:
            consensus = 0.5  # No data → uninformative
        else:
            total_weight = sum(w for _, w in probs)
            consensus = sum(p * w for p, w in probs) / total_weight

            # Compute disagreement across methods
            if n_methods >= 2:
                method_probs = [p for p, _ in probs]
                mean_p = sum(method_probs) / len(method_probs)
                variance = sum((p - mean_p) ** 2 for p in method_probs) / len(method_probs)
                disagreement = math.sqrt(variance)

            # Shrink toward 0.5 when methods strongly disagree
            if disagreement > 0.15:
                shrinkage = min(0.3, disagreement - 0.15)
                consensus = consensus * (1.0 - shrinkage) + 0.5 * shrinkage

        return ImpliedProbResult(
            vertical_spread_prob=v_prob,
            zscore_prob=z_prob,
            touch_prob=t_prob,
            american_prob=a_prob,
            bem=bem_prob,
            breeden_litz=bl_prob,
            consensus=max(0.01, min(0.99, consensus)),
            disagreement_std=disagreement,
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
