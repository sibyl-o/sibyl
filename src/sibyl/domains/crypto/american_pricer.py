"""Barone-Adesi & Whaley (1987) American option approximation.

Provides a closed-form approximation to American option prices by adding
an early-exercise premium to the European Black-Scholes price.  The
critical stock price S* (where early exercise is optimal) is found via
Newton-Raphson iteration.

For prediction markets (Kalshi/Polymarket), this models the
early-close feature: contracts can be settled before expiry, making
them functionally American-style.

The BAW approximation:
    C_am(S, K, T, r, σ) = C_bs(S, K, T, r, σ) + A₂ · (S/S*)^q₂   if S < S*
                         = S - K                                      if S >= S*

where q₂ and A₂ are derived from the quadratic equation that the
early-exercise boundary must satisfy.

References:
    Barone-Adesi, G. & Whaley, R. (1987). "Efficient Analytic
    Approximation of American Option Values." Journal of Finance 42(2).

Usage::

    from sibyl.domains.crypto.american_pricer import BAWPricer

    pricer = BAWPricer()
    result = pricer.price_call(S=60000, K=65000, T=0.1, r=0.05, sigma=0.5)
    prob = pricer.implied_probability(S=60000, target=65000, T=0.1, sigma=0.5)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Standard normal CDF and PDF using math.erfc (no scipy dependency)
_SQRT2 = math.sqrt(2.0)
_SQRT2PI = math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    """Standard normal CDF using math.erfc."""
    return 0.5 * math.erfc(-x / _SQRT2)


def _norm_pdf(x: float) -> float:
    """Standard normal PDF."""
    return math.exp(-0.5 * x * x) / _SQRT2PI


@dataclass
class BAWResult:
    """Result of BAW American option pricing.

    Attributes:
        european_price: Black-Scholes European option price.
        american_price: BAW American option price (>= european).
        early_exercise_premium: Difference (american - european).
        critical_price: S* — spot price above which early exercise is optimal.
        implied_prob: Implied probability derived from American price.
    """

    european_price: float
    american_price: float
    early_exercise_premium: float
    critical_price: float
    implied_prob: float | None = None


class BAWPricer:
    """Barone-Adesi & Whaley American option approximation.

    Parameters:
        risk_free_rate: Annualized risk-free rate. Default 0.05.
        max_iterations: Newton-Raphson iterations for S*. Default 100.
        tol: Convergence tolerance for S*. Default 1e-8.
    """

    def __init__(
        self,
        risk_free_rate: float = 0.05,
        max_iterations: int = 100,
        tol: float = 1e-8,
    ) -> None:
        self._r = risk_free_rate
        self._max_iter = max_iterations
        self._tol = tol

    def _bs_call(self, S: float, K: float, T: float, sigma: float, r: float | None = None) -> float:
        """European Black-Scholes call price.

        ``r`` defaults to ``self._r`` but may be overridden so a per-call rate
        flows through consistently. Previously these helpers always used
        ``self._r`` even when ``price_call`` received a different ``r``, so the
        European leg and the BAW parameters disagreed — a latent bug surfaced by
        cross-language differential testing (harmless on the default path, where
        ``r is None`` and the production code uses the constructor's rate).
        """
        r = r if r is not None else self._r
        if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
            return max(S - K, 0.0)

        sqrt_T = math.sqrt(T)
        d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * sqrt_T)
        d2 = d1 - sigma * sqrt_T

        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)

    def _bs_put(self, S: float, K: float, T: float, sigma: float, r: float | None = None) -> float:
        """European Black-Scholes put price via put-call parity."""
        r = r if r is not None else self._r
        call = self._bs_call(S, K, T, sigma, r)
        return call - S + K * math.exp(-r * T)

    def _bs_delta(
        self, S: float, K: float, T: float, sigma: float, r: float | None = None
    ) -> float:
        """Black-Scholes call delta (dC/dS)."""
        r = r if r is not None else self._r
        if T <= 0 or sigma <= 0 or S <= 0 or K <= 0:
            return 1.0 if S > K else 0.0

        sqrt_T = math.sqrt(T)
        d1 = (math.log(S / K) + (r + 0.5 * sigma**2) * T) / (sigma * sqrt_T)
        return _norm_cdf(d1)

    def price_call(
        self,
        S: float,
        K: float,
        T: float,
        sigma: float,
        r: float | None = None,
    ) -> BAWResult:
        """Price an American call option using BAW approximation.

        Args:
            S: Current spot price.
            K: Strike price.
            T: Time to expiry in years.
            sigma: Implied volatility (annualized).
            r: Override risk-free rate (uses instance default if None).

        Returns:
            BAWResult with European price, American price, and premium.
        """
        r = r if r is not None else self._r

        # Edge cases
        if T <= 1e-10:
            intrinsic = max(S - K, 0.0)
            return BAWResult(
                european_price=intrinsic,
                american_price=intrinsic,
                early_exercise_premium=0.0,
                critical_price=K,
            )

        if sigma <= 1e-10:
            # Zero vol: deterministic
            fwd = S * math.exp(r * T)
            val = max(fwd - K, 0.0) * math.exp(-r * T)
            return BAWResult(
                european_price=val,
                american_price=max(val, max(S - K, 0.0)),
                early_exercise_premium=0.0,
                critical_price=K,
            )

        # BAW parameters
        M = 2 * r / (sigma**2)
        N_val = 2 * (r) / (sigma**2)  # b = r for non-dividend case
        K_val = 1 - math.exp(-r * T)

        q2 = (-(N_val - 1) + math.sqrt((N_val - 1) ** 2 + 4 * M / K_val)) / 2

        # Find critical price S* via Newton-Raphson
        # Initial guess: S* = K + some premium
        S_star = K * 1.5  # Initial guess above strike

        for _ in range(self._max_iter):
            c_bs = self._bs_call(S_star, K, T, sigma, r)
            delta = self._bs_delta(S_star, K, T, sigma, r)

            # Equation: S* - K = c_bs(S*) + (1 - delta(S*)) * S* / q2
            lhs = S_star - K
            rhs = c_bs + (1.0 - delta) * S_star / q2

            # Newton step: f(S*) = lhs - rhs = 0
            f_val = lhs - rhs
            # Approximate derivative (avoid second-order Greeks)
            eps = S_star * 1e-5
            c_bs_up = self._bs_call(S_star + eps, K, T, sigma, r)
            delta_up = self._bs_delta(S_star + eps, K, T, sigma, r)
            rhs_up = c_bs_up + (1.0 - delta_up) * (S_star + eps) / q2
            f_up = (S_star + eps) - K - rhs_up

            f_prime = (f_up - f_val) / eps
            if abs(f_prime) < 1e-15:
                break

            S_star_new = S_star - f_val / f_prime
            # Clamp S* to reasonable range
            S_star_new = max(K * 0.5, min(S_star_new, K * 10))

            if abs(S_star_new - S_star) < self._tol:
                S_star = S_star_new
                break
            S_star = S_star_new

        # Compute American call price
        c_european = self._bs_call(S, K, T, sigma, r)

        if S >= S_star:
            # Exercise immediately
            c_american = S - K
        else:
            # Early exercise premium
            A2 = (S_star / q2) * (1.0 - self._bs_delta(S_star, K, T, sigma, r))
            premium = A2 * (S / S_star) ** q2
            c_american = c_european + premium

        # Ensure American >= European >= 0
        c_american = max(c_american, c_european, 0.0)

        return BAWResult(
            european_price=c_european,
            american_price=c_american,
            early_exercise_premium=c_american - c_european,
            critical_price=S_star,
        )

    def implied_probability(
        self,
        S: float,
        target: float,
        T: float,
        sigma: float,
    ) -> float | None:
        """Compute implied probability of S > target using BAW.

        Uses the American call option pricing to derive P(S > target):
            P = C_am(S, K=target, T, σ) / (S - K * e^(-rT))  (normalized)

        For prediction markets, this gives the probability that the
        underlying exceeds the target price before or at expiry.

        Returns:
            Float probability in [0.01, 0.99], or None if computation fails.
        """
        try:
            if T <= 0 or sigma <= 0:
                return 0.99 if S > target else 0.01

            # Compute BAW American call price
            baw_result = self.price_call(S, K=target, T=T, sigma=sigma)
            c_am = baw_result.american_price

            # European d2 for baseline probability
            sqrt_T = math.sqrt(T)
            d1 = (math.log(S / target) + (self._r + 0.5 * sigma**2) * T) / (sigma * sqrt_T)
            d2 = d1 - sigma * sqrt_T
            prob_eu = _norm_cdf(d2)

            # European call price for comparison
            discount = math.exp(-self._r * T)
            c_eu = S * _norm_cdf(d1) - target * discount * _norm_cdf(d2)

            # American adjustment: scale European probability by the ratio
            # of American to European price (captures early exercise premium).
            # When C_am > C_bs, the American probability is higher because
            # early exercise makes it more likely to settle in-the-money.
            if c_eu > 1e-10:
                am_ratio = min(c_am / c_eu, 2.0)  # Cap at 2x to avoid extremes
                prob = prob_eu * am_ratio
            else:
                prob = prob_eu

            return max(0.01, min(0.99, prob))

        except Exception:
            logger.debug("BAW implied probability failed", exc_info=True)
            return None
