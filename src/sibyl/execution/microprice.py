"""Stoikov volume-weighted microprice estimator.

Improves on naive bid-ask midpoint by incorporating order book imbalance.
When bid_size >> ask_size (buy pressure), fair value shifts toward the ask.
"""

from __future__ import annotations


def compute_microprice(
    bid_cents: int,
    ask_cents: int,
    bid_size: int,
    ask_size: int,
) -> float:
    """Volume-weighted microprice from top-of-book.

    Parameters
    ----------
    bid_cents, ask_cents : int
        Best bid/ask in cents.
    bid_size, ask_size : int
        Quantity at best bid/ask.

    Returns
    -------
    float
        Microprice estimate in cents (not rounded).
    """
    if bid_size + ask_size <= 0:
        return (bid_cents + ask_cents) / 2.0
    mid = (bid_cents + ask_cents) / 2.0
    imbalance = bid_size / (bid_size + ask_size) - 0.5
    half_spread = (ask_cents - bid_cents) / 2.0
    return mid + imbalance * half_spread * 2.0
