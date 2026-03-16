"""Kelly criterion adapted for options positions.

Accounts for asymmetric payoffs, premium decay, and multi-leg sizing.
Standard Kelly assumes symmetric binary bets; options have capped downside
(premium paid) and variable upside, plus time-decay (theta) that erodes
position value.  This module provides a calculator that:

1. Computes Kelly fraction for binary-style option payoffs.
2. Adjusts for time decay — shorter DTE → smaller positions.
3. Adjusts for IV/RV divergence — expensive options → smaller positions.
4. Sizes multi-leg structures by max-loss of the combined position.
5. Approximates Greeks exposure for risk reporting.

Usage:
    from sibyl.trading.kelly_options import KellyOptionsCalculator

    calc = KellyOptionsCalculator()
    result = calc.size_position(
        probability=0.65,
        strike=150.0,
        premium=5.0,
        spot=148.0,
        dte=21,
        portfolio_value=100_000.0,
    )
    print(result.contracts, result.kelly_fraction)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KellyOptionsConfig:
    """Configuration for options Kelly sizing.

    Attributes:
        max_premium_pct: Maximum premium as fraction of portfolio value.
        min_expected_value: Minimum expected value (as fraction) to enter.
        vol_scaling: Whether to adjust size for IV/RV divergence.
        time_decay_adjustment: Whether to scale down for short DTE.
        max_kelly_fraction: Hard cap on Kelly fraction (quarter-Kelly default).
    """

    max_premium_pct: float = 0.05
    min_expected_value: float = 0.10
    vol_scaling: bool = True
    time_decay_adjustment: bool = True
    max_kelly_fraction: float = 0.25


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class KellyOptionsResult:
    """Result of options Kelly sizing calculation.

    Attributes:
        contracts: Number of contracts to trade (always >= 0).
        premium: Total premium outlay in dollars.
        kelly_fraction: Raw Kelly fraction before caps.
        expected_value: Expected value as a fraction of premium.
        risk_adjusted_size: Kelly fraction after time/vol adjustments.
        greeks_impact: Approximate Greeks exposure (delta, gamma, theta, vega).
    """

    contracts: int
    premium: float
    kelly_fraction: float
    expected_value: float
    risk_adjusted_size: float
    greeks_impact: dict[str, float] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Calculator
# ---------------------------------------------------------------------------


class KellyOptionsCalculator:
    """Kelly criterion calculator for options positions."""

    def __init__(self, config: KellyOptionsConfig | None = None) -> None:
        self._config = config or KellyOptionsConfig()

    # -- public API ----------------------------------------------------------

    def size_position(
        self,
        probability: float,
        strike: float,
        premium: float,
        spot: float,
        dte: int,
        portfolio_value: float,
        *,
        iv: float | None = None,
        rv: float | None = None,
    ) -> KellyOptionsResult:
        """Compute option position size using adapted Kelly criterion.

        Args:
            probability: Estimated probability of finishing ITM (0-1).
            strike: Option strike price in dollars.
            premium: Per-contract premium in dollars (price per share).
            spot: Current underlying price.
            dte: Days to expiry.
            portfolio_value: Total portfolio value in dollars.
            iv: Implied volatility (annualised, optional).
            rv: Realised volatility (annualised, optional).

        Returns:
            KellyOptionsResult with sizing and Greeks.
        """
        # Guard: degenerate inputs
        if premium <= 0 or portfolio_value <= 0 or probability < 0 or probability > 1:
            return self._zero_result()

        # 1. Payout ratio: (max_payoff - premium) / premium
        #    For a long call/put the max realistic payoff per share is
        #    (strike - premium) for a put or unbounded for a call;
        #    we approximate max payoff as strike for puts or use the
        #    standard binary formula: b = (100 - premium) / premium
        #    when strike == 0 (prediction market style).
        #    General case: b = max(intrinsic_at_expiry, strike) / premium
        #    But for Kelly sizing the relevant quantity is the *risk-reward*
        #    ratio: how much you win vs how much you lose.
        #    We treat premium as the total risk and max_payoff as the
        #    expected gross return.
        max_payoff = abs(strike - spot) + premium  # rough directional payoff
        if max_payoff <= premium:
            max_payoff = 2.0 * premium  # at least 1:1 fallback

        payout_ratio = (max_payoff - premium) / premium

        # 2. Expected value check
        ev = probability * payout_ratio - (1.0 - probability)
        if ev < self._config.min_expected_value:
            logger.debug(
                "kelly_options.ev_too_low",
                ev=round(ev, 4),
                min_ev=self._config.min_expected_value,
            )
            return self._zero_result()

        # 3. Kelly fraction for binary payoff
        kelly = self.kelly_fraction_binary(probability, payout_ratio)

        if kelly <= 0:
            return self._zero_result()

        # 4. Adjustments
        adjusted = kelly

        if self._config.time_decay_adjustment:
            adjusted = self.time_decay_adjustment(adjusted, dte)

        if self._config.vol_scaling and iv is not None and rv is not None:
            adjusted = self.vol_scale(adjusted, iv, rv)

        # Cap at max Kelly fraction
        adjusted = min(adjusted, self._config.max_kelly_fraction)

        if adjusted <= 0:
            return self._zero_result()

        # 5. Convert to contracts
        #    Each option contract controls 100 shares, so cost = premium * 100.
        contract_cost = premium * 100.0

        # Premium cap: total premium <= max_premium_pct * portfolio
        max_premium_budget = self._config.max_premium_pct * portfolio_value

        # Dollar amount to allocate from Kelly
        kelly_dollars = adjusted * portfolio_value

        # Take the more conservative of Kelly allocation and premium cap
        dollars_to_spend = min(kelly_dollars, max_premium_budget)

        contracts = int(math.floor(dollars_to_spend / contract_cost)) if contract_cost > 0 else 0
        contracts = max(contracts, 0)

        total_premium = contracts * contract_cost

        # 6. Greeks approximation
        greeks = self._approximate_greeks(
            probability=probability,
            premium=premium,
            spot=spot,
            strike=strike,
            dte=dte,
            contracts=contracts,
        )

        return KellyOptionsResult(
            contracts=contracts,
            premium=total_premium,
            kelly_fraction=kelly,
            expected_value=ev,
            risk_adjusted_size=adjusted,
            greeks_impact=greeks,
        )

    def kelly_fraction_binary(self, p_win: float, payout_ratio: float) -> float:
        """Kelly fraction for a binary payoff.

        f* = (p * b - q) / b

        where:
            p = probability of winning
            q = 1 - p
            b = payout ratio = (max_payoff - premium) / premium

        Args:
            p_win: Probability of the option finishing ITM.
            payout_ratio: Reward-to-risk ratio.

        Returns:
            Optimal Kelly fraction (can be negative = don't bet).
        """
        if payout_ratio <= 0:
            return 0.0
        q = 1.0 - p_win
        return (p_win * payout_ratio - q) / payout_ratio

    def time_decay_adjustment(self, kelly: float, dte: int) -> float:
        """Scale Kelly down as expiry approaches.

        factor = min(1.0, dte / 30).  Short DTE means faster theta
        burn and less time for the move to materialise → smaller size.

        Args:
            kelly: Unadjusted Kelly fraction.
            dte: Days to expiry.

        Returns:
            Adjusted Kelly fraction.
        """
        if dte <= 0:
            return 0.0
        factor = min(1.0, dte / 30.0)
        return kelly * factor

    def vol_scale(self, kelly: float, iv: float, rv: float) -> float:
        """Adjust Kelly for IV/RV divergence.

        If IV > RV, options are expensive → reduce size.
        If IV < RV, options are cheap  → increase size (up to cap).

        factor = RV / IV, clamped to [0.5, 1.5].

        Args:
            kelly: Current Kelly fraction.
            iv: Implied volatility (annualised).
            rv: Realised volatility (annualised).

        Returns:
            Vol-adjusted Kelly fraction.
        """
        if iv <= 0 or rv <= 0:
            return kelly
        factor = rv / iv
        factor = max(0.5, min(1.5, factor))
        return kelly * factor

    def multi_leg_size(
        self,
        legs: list[dict[str, float]],
        portfolio_value: float,
    ) -> dict[str, int]:
        """Size a multi-leg options structure by max loss.

        Each leg is a dict with keys:
            - name: str identifying the leg
            - probability: float, prob of ITM
            - premium: float, per-share premium
            - direction: float, +1 for long, -1 for short
            - payout_ratio: float (optional, defaults to 1.0)

        The structure's max loss is used as the denominator for
        Kelly sizing, ensuring the portfolio can absorb the worst case.

        Args:
            legs: List of leg specifications.
            portfolio_value: Total portfolio value in dollars.

        Returns:
            Dict mapping leg name → number of contracts.
        """
        if not legs or portfolio_value <= 0:
            return {}

        # Compute max loss of the structure (sum of all premium outflows)
        max_loss = 0.0
        for leg in legs:
            direction = leg.get("direction", 1.0)
            premium = leg.get("premium", 0.0)
            if direction > 0:
                # Long leg: max loss is premium paid
                max_loss += premium * 100.0
            else:
                # Short leg: premium received (reduces max loss)
                max_loss -= premium * 100.0

        # If structure has net credit (max_loss <= 0), use absolute value
        # for sizing but the risk is the width of strikes minus credit
        max_loss = max(abs(max_loss), 1.0)

        # Weighted average probability and payout for Kelly
        total_weight = 0.0
        weighted_p = 0.0
        weighted_b = 0.0

        for leg in legs:
            p = leg.get("probability", 0.5)
            b = leg.get("payout_ratio", 1.0)
            w = abs(leg.get("premium", 1.0))
            weighted_p += p * w
            weighted_b += b * w
            total_weight += w

        if total_weight > 0:
            avg_p = weighted_p / total_weight
            avg_b = weighted_b / total_weight
        else:
            avg_p = 0.5
            avg_b = 1.0

        kelly = self.kelly_fraction_binary(avg_p, avg_b)
        kelly = max(0.0, min(kelly, self._config.max_kelly_fraction))

        if kelly <= 0:
            return {str(leg.get("name", f"leg_{i}")): 0 for i, leg in enumerate(legs)}

        # Dollar budget from Kelly
        budget = kelly * portfolio_value
        # Cap at max premium percentage
        budget = min(budget, self._config.max_premium_pct * portfolio_value)

        # Number of structure units we can afford
        units = int(math.floor(budget / max_loss)) if max_loss > 0 else 0
        units = max(units, 0)

        result: dict[str, int] = {}
        for i, leg in enumerate(legs):
            name = str(leg.get("name", f"leg_{i}"))
            result[name] = units

        return result

    # -- private helpers -----------------------------------------------------

    def _approximate_greeks(
        self,
        probability: float,
        premium: float,
        spot: float,
        strike: float,
        dte: int,
        contracts: int,
    ) -> dict[str, float]:
        """Approximate Greeks for risk reporting.

        These are rough estimates, not Black-Scholes exact:
        - delta ~ probability (N(d1) proxy)
        - theta ~ -premium / max(dte, 1) per day
        - gamma ~ based on ATM proximity (peaks at ATM)
        - vega ~ based on ATM proximity and DTE
        """
        multiplier = contracts * 100  # shares controlled

        # Delta: probability is a proxy for N(d1)
        delta = probability * multiplier

        # Theta: linear approximation of daily decay
        safe_dte = max(dte, 1)
        theta = -(premium / safe_dte) * multiplier

        # Gamma: peaks when near ATM, decays away
        moneyness = abs(spot - strike) / spot if spot > 0 else 1.0
        # Gaussian-like shape around ATM
        gamma_raw = math.exp(-0.5 * (moneyness / 0.05) ** 2) if moneyness < 1.0 else 0.0
        tau = safe_dte / 365.0
        gamma = gamma_raw / (spot * max(tau, 0.01) ** 0.5) * multiplier * 0.01

        # Vega: proportional to sqrt(tau) and ATM proximity
        vega = gamma_raw * spot * max(tau, 0.01) ** 0.5 * 0.01 * multiplier

        return {
            "delta": round(delta, 4),
            "gamma": round(gamma, 6),
            "theta": round(theta, 4),
            "vega": round(vega, 4),
        }

    def _zero_result(self) -> KellyOptionsResult:
        """Return a zero-sized result."""
        return KellyOptionsResult(
            contracts=0,
            premium=0.0,
            kelly_fraction=0.0,
            expected_value=0.0,
            risk_adjusted_size=0.0,
            greeks_impact={"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0},
        )
