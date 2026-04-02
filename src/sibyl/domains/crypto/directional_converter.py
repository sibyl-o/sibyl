"""Convert directional probability forecasts to per-contract edge estimates.

A directional model predicts P(BTC goes up over N days) — a single scalar.
To trade binary contracts (e.g., "BTC above $100K by Friday"), we need
per-contract probability estimates at each strike in the contract menu.

The conversion uses Black-Scholes as the translator: given a directional
forecast d_prob and implied volatility, adjust the BS digital option
probability N(d2) to account for the model's directional view:

    adjusted_prob(K) = N(d2 + alpha)

where alpha = Phi_inv(d_prob) - Phi_inv(0.5) is the directional adjustment
in standard-normal space. When d_prob > 0.5 (bullish), alpha > 0 and all
strikes shift up in probability. When d_prob < 0.5 (bearish), alpha < 0.

Usage:
    from sibyl.domains.crypto.directional_converter import DirectionalConverter

    converter = DirectionalConverter()
    edges = converter.convert(
        d_prob=0.62,        # Model says 62% chance BTC goes up
        spot=100_000,
        vol=0.65,
        strikes=[90_000, 95_000, 100_000, 105_000, 110_000],
        expiry_days=7,
        market_prices={90_000: 85, 95_000: 68, 100_000: 50, ...},  # cents
    )
    # edges = [ContractEdge(strike=90000, model_prob=88, market_price=85, edge=3), ...]
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class DirectionalEdge:
    """Edge estimate for a single binary contract derived from directional forecast."""

    strike: float
    expiry_days: int
    model_prob_cents: int  # 1-99, directional-adjusted BS probability
    market_price_cents: int  # Current market mid
    gross_edge_cents: int  # model_prob - market_price
    direction: str  # "yes" or "no"


def _norm_cdf(x: float) -> float:
    """Standard normal CDF using erfc for numerical stability."""
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _norm_ppf(p: float) -> float:
    """Inverse standard normal CDF (quantile function).

    Uses the rational approximation from Abramowitz & Stegun (1964).
    Accurate to ~4.5 decimal places for 0.0001 < p < 0.9999.
    """
    if p <= 0:
        return -8.0
    if p >= 1:
        return 8.0

    # Coefficients for rational approximation
    a = [
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    ]
    b = [
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    ]
    c = [
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    ]
    d = [
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    ]

    p_low = 0.02425
    p_high = 1 - p_low

    if p < p_low:
        q = math.sqrt(-2 * math.log(p))
        return (
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        return (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
        ) / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)
    else:
        q = math.sqrt(-2 * math.log(1 - p))
        return -(
            ((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]
        ) / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)


class DirectionalConverter:
    """Convert directional forecast to per-contract edge estimates.

    The key insight: a directional model predicts market direction,
    and Black-Scholes converts that direction into contract probabilities.
    This separates "alpha prediction" (what ML should do) from "option
    pricing" (what BS already does well).
    """

    def __init__(self, risk_free_rate: float = 0.045) -> None:
        self._r = risk_free_rate

    def convert(
        self,
        d_prob: float,
        spot: float,
        vol: float,
        strikes: list[float],
        expiry_days: int,
        market_prices: dict[float, int] | None = None,
        min_edge_cents: int = 3,
    ) -> list[DirectionalEdge]:
        """Convert directional probability to per-contract edges.

        Args:
            d_prob: Directional probability (0-1), P(asset goes up).
            spot: Current spot price.
            vol: Implied or realized volatility (annualized).
            strikes: List of contract strike prices.
            expiry_days: Days to contract expiry.
            market_prices: Dict of strike -> market mid price in cents.
                If None, only model probabilities are returned.
            min_edge_cents: Minimum edge to include in results.

        Returns:
            List of DirectionalEdge objects for contracts with sufficient edge.
        """
        if spot <= 0 or vol <= 0 or expiry_days <= 0:
            return []

        tte = expiry_days / 365.0
        sqrt_t = math.sqrt(tte)

        # Directional adjustment in standard-normal space:
        # alpha shifts all strike probabilities by the model's directional view
        alpha = _norm_ppf(max(0.01, min(0.99, d_prob))) - _norm_ppf(0.5)

        edges: list[DirectionalEdge] = []

        for strike in strikes:
            if strike <= 0:
                continue

            # BS d2 for this strike
            d2 = (math.log(spot / strike) + (self._r - 0.5 * vol**2) * tte) / (vol * sqrt_t)

            # Adjust d2 by directional alpha
            adjusted_d2 = d2 + alpha

            # Directional-adjusted probability
            adj_prob = _norm_cdf(adjusted_d2)
            adj_prob_cents = max(1, min(99, round(adj_prob * 100)))

            # Compute edge if market prices available
            if market_prices and strike in market_prices:
                market_mid = market_prices[strike]
                gross_edge = adj_prob_cents - market_mid

                if abs(gross_edge) >= min_edge_cents:
                    direction = "yes" if gross_edge > 0 else "no"
                    edges.append(
                        DirectionalEdge(
                            strike=strike,
                            expiry_days=expiry_days,
                            model_prob_cents=adj_prob_cents,
                            market_price_cents=market_mid,
                            gross_edge_cents=gross_edge,
                            direction=direction,
                        )
                    )
            else:
                # No market prices — include all for informational purposes
                edges.append(
                    DirectionalEdge(
                        strike=strike,
                        expiry_days=expiry_days,
                        model_prob_cents=adj_prob_cents,
                        market_price_cents=0,
                        gross_edge_cents=0,
                        direction="yes" if adj_prob > 0.5 else "no",
                    )
                )

        return edges
