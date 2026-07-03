"""src/sibyl/trading/basis/math.py — pure basis/carry arithmetic (calendar-365).

365 calendar-day annualization matches the funding-harvest convention
(FundingOpportunity.apy_equivalent), NOT the 252 trading-day factors used
by TSMOM — a cash-and-carry accrues over calendar days.
"""

from __future__ import annotations

BPS = 10_000.0
DAYS_PER_YEAR = 365.0


def annualized_basis_bps(
    *, futures_price_cents: int, spot_price_cents: int, days_to_expiry: int
) -> float:
    if days_to_expiry <= 0:
        raise ValueError(f"days_to_expiry must be positive, got {days_to_expiry}")
    if futures_price_cents <= 0 or spot_price_cents <= 0:
        raise ValueError("prices must be positive integer cents")
    raw = futures_price_cents / spot_price_cents - 1.0
    return raw * (DAYS_PER_YEAR / days_to_expiry) * BPS


def net_carry_bps(
    *,
    gross_basis_bps: float,
    days_to_expiry: int,
    spot_round_trip_bps: float,
    futures_round_trip_cents: int,
    notional_cents: int,
    financing_drag_bps: float,
) -> float:
    if days_to_expiry <= 0:
        raise ValueError(f"days_to_expiry must be positive, got {days_to_expiry}")
    if notional_cents <= 0:
        raise ValueError("notional_cents must be positive")
    futures_rt_bps = futures_round_trip_cents / notional_cents * BPS
    amortized_cost_bps = (spot_round_trip_bps + futures_rt_bps) * (DAYS_PER_YEAR / days_to_expiry)
    return gross_basis_bps - amortized_cost_bps - financing_drag_bps
