"""Real, signed Black-Scholes greeks for a short cash-secured-put book.

This replaces the OCaml CSP engine's hardcoded ``portfolio_greeks()`` —
``delta=-0.25*n`` (the SIGN WAS INVERTED: a *sold* put is *long* delta),
``gamma=0``, ``vega=0`` — which left the CVaR / greeks-stress / vega / gamma
risk gates as blind no-ops on a book that is genuinely short vega and short
gamma (ADR-021 dx-paper review, 2026-06-29).

Sign convention for a SHORT (sold) put, per contract:
    delta  > 0   (long delta — you profit if the underlying rises)
    gamma  < 0   (short gamma)
    vega   < 0   (short vega — an IV spike hurts; this is the risk the
                   IV-rank >= 50 entry gate is paid to take)
    theta  > 0   (long theta — you collect time decay)

We reuse ``sibyl.pricing.bs.bs_greeks`` (which returns LONG-option greeks in
the standard convention: put delta in [-1, 0], gamma/vega positive) and negate
for the short side, scaling by the contract multiplier and signed quantity.
"""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.pricing.bs import bs_greeks

OPTION_MULTIPLIER = 100  # one US equity option contract controls 100 shares


@dataclass(frozen=True)
class PositionGreeks:
    """Aggregate greeks for one or more short-put positions.

    Per-share units (delta dimensionless, gamma per $1, vega per 1% vol,
    theta per day) already multiplied by the contract multiplier and the
    (negative, for short) signed quantity. Sum across positions to get the
    book greeks.
    """

    delta: float
    gamma: float
    vega: float
    theta: float

    def __add__(self, other: PositionGreeks) -> PositionGreeks:
        return PositionGreeks(
            delta=self.delta + other.delta,
            gamma=self.gamma + other.gamma,
            vega=self.vega + other.vega,
            theta=self.theta + other.theta,
        )


def short_put_greeks(
    *,
    spot: float,
    strike: float,
    tte_years: float,
    iv: float,
    rate: float = 0.04,
    contracts: int = 1,
) -> PositionGreeks:
    """Signed greeks for selling ``contracts`` puts (strike, expiry, iv).

    Returns the SHORT-side, multiplier- and quantity-scaled greeks. A single
    sold put therefore has positive delta, negative gamma, negative vega,
    positive theta — the opposite sign to the long-option greeks ``bs_greeks``
    returns. ``contracts`` is the number sold (>= 1); the short side is applied
    here, callers pass a positive count.
    """
    g = bs_greeks(spot, strike, tte_years, iv, rate, option_type="put")
    # Short side: negate the long-option greeks. Scale by multiplier × count.
    scale = -OPTION_MULTIPLIER * contracts
    return PositionGreeks(
        delta=g.delta * scale,
        gamma=g.gamma * scale,
        vega=g.vega * scale,
        theta=g.theta * scale,
    )


def aggregate_book_greeks(positions: list[PositionGreeks]) -> PositionGreeks:
    """Sum signed greeks across a book of short-put positions."""
    total = PositionGreeks(0.0, 0.0, 0.0, 0.0)
    for p in positions:
        total = total + p
    return total
