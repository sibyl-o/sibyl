"""Canonical Black-Scholes pricer for Sibyl.

This is the single source of truth for BS pricing in Python. Before this
module existed, 7+ implementations drifted independently across:
- execution/price_feed.py  (d2-only prob of ITM)
- domains/crypto/american_pricer.py  (BS call + delta)
- domains/crypto/options_implied.py  (d2-only)
- domains/crypto/uncertain_vol.py
- domains/shared/logit_diffusion.py
- domains/weather/feature_extractor.py
- backtesting/multi_domain.py

Future call sites should import from here. Shared test vectors in
tests/unit/pricing/test_bs_vectors.py are validated against both this Python
module and OCaml's ocaml/lib/pricing/black_scholes.ml — changes to either
side must keep those vectors passing, preventing drift.

Conventions:
- All rates/vols are annualized decimals (0.05 = 5%, 0.30 = 30% vol)
- `tte` in years (30 days = 30/365.25)
- `option_type` is "call" or "put"
- Uses math.erfc for normal CDF (no scipy dep — matches testing.md rule)
"""

from __future__ import annotations

import math
from dataclasses import dataclass


def norm_cdf(x: float) -> float:
    """Standard normal CDF. Uses erfc to match OCaml's implementation exactly."""
    return 0.5 * math.erfc(-x / math.sqrt(2))


def norm_pdf(x: float) -> float:
    """Standard normal PDF."""
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def d1_d2(
    spot: float, strike: float, tte: float, vol: float, rate: float
) -> tuple[float, float]:
    """Compute the d1, d2 values used throughout BS formulas.

    Raises:
        ValueError if any input is non-positive.
    """
    if spot <= 0:
        raise ValueError(f"spot must be positive, got {spot}")
    if strike <= 0:
        raise ValueError(f"strike must be positive, got {strike}")
    if tte <= 0:
        raise ValueError(f"tte must be positive, got {tte}")
    if vol <= 0:
        raise ValueError(f"vol must be positive, got {vol}")

    sqrt_t = math.sqrt(tte)
    d1 = (math.log(spot / strike) + (rate + 0.5 * vol * vol) * tte) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    return d1, d2


def bs_price(
    spot: float,
    strike: float,
    tte: float,
    vol: float,
    rate: float,
    option_type: str = "call",
) -> float:
    """Black-Scholes option price.

    Args:
        spot: underlying price
        strike: strike price
        tte: time to expiry in years
        vol: annualized implied vol
        rate: annualized risk-free rate
        option_type: "call" or "put"

    Returns:
        Option price in same units as spot.
    """
    d1, d2 = d1_d2(spot, strike, tte, vol, rate)
    discount = math.exp(-rate * tte)
    if option_type == "call":
        return spot * norm_cdf(d1) - strike * discount * norm_cdf(d2)
    elif option_type == "put":
        return strike * discount * norm_cdf(-d2) - spot * norm_cdf(-d1)
    raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")


@dataclass(frozen=True, slots=True)
class Greeks:
    """Full Greek decomposition.

    Units:
    - price: same as spot
    - delta: dimensionless, [0,1] for calls, [-1,0] for puts
    - gamma: per-$1 move in underlying
    - theta: per-day (annualized / 365.25)
    - vega: per-1-vol-point (e.g. 0.01 → vega × 0.01 = price change for 1% vol shift)
    - rho: per-1-rate-point
    """

    price: float
    delta: float
    gamma: float
    theta: float
    vega: float
    rho: float


def bs_greeks(
    spot: float,
    strike: float,
    tte: float,
    vol: float,
    rate: float,
    option_type: str = "call",
) -> Greeks:
    """Compute BS price + full Greeks in one pass."""
    d1, d2 = d1_d2(spot, strike, tte, vol, rate)
    discount = math.exp(-rate * tte)
    pdf_d1 = norm_pdf(d1)

    gamma = pdf_d1 / (spot * vol * math.sqrt(tte))
    vega = spot * pdf_d1 * math.sqrt(tte) / 100.0  # per 1% vol shift

    if option_type == "call":
        price = spot * norm_cdf(d1) - strike * discount * norm_cdf(d2)
        delta = norm_cdf(d1)
        theta_ann = -spot * pdf_d1 * vol / (2.0 * math.sqrt(tte)) \
            - rate * strike * discount * norm_cdf(d2)
        rho = strike * tte * discount * norm_cdf(d2) / 100.0
    elif option_type == "put":
        price = strike * discount * norm_cdf(-d2) - spot * norm_cdf(-d1)
        delta = norm_cdf(d1) - 1.0
        theta_ann = -spot * pdf_d1 * vol / (2.0 * math.sqrt(tte)) \
            + rate * strike * discount * norm_cdf(-d2)
        rho = -strike * tte * discount * norm_cdf(-d2) / 100.0
    else:
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")

    theta_per_day = theta_ann / 365.25
    return Greeks(price=price, delta=delta, gamma=gamma, theta=theta_per_day,
                  vega=vega, rho=rho)


def prob_itm(
    spot: float,
    strike: float,
    tte: float,
    vol: float,
    rate: float,
    option_type: str = "call",
) -> float:
    """Risk-neutral probability of finishing in-the-money.

    For a call: P(S_T > K) = N(d2).
    For a put:  P(S_T < K) = N(-d2).

    This is the formula many "option-implied probability" features need.
    """
    _, d2 = d1_d2(spot, strike, tte, vol, rate)
    if option_type == "call":
        return norm_cdf(d2)
    elif option_type == "put":
        return norm_cdf(-d2)
    raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
