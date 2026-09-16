"""Exact outcome contracts shared by economics pricing and settlement.

CPI is the original BLS headline, seasonally adjusted, one-month percentage
change as reported to one decimal. Fed decisions are changes to the target
range, in basis points; the effective overnight rate is a different variable.
"""

from __future__ import annotations

from decimal import ROUND_FLOOR, Decimal

CPI_MOM_TARGET = "us_cpi_u_sa_mom_pct_reported_1dp_v1"
FED_DELTA_TARGET = "us_fomc_target_range_change_bps_v1"
FED_CATEGORIES = ("H0", "H25", "H26", "C25", "C26")
# SettlementEvent's binary outcome/optional scalar does not establish original
# source lineage or deduplicate multiple strikes on one release.
BINARY_UPDATE_UNSUPPORTED = frozenset({"CPI", "FED_DECISION", "FED_COMBO"})


def fed_category_fields(category: str) -> dict:
    """Return the supported exact/tail category, without legacy ticker guesses."""
    if category not in FED_CATEGORIES:
        raise ValueError(f"Unsupported Fed decision category: {category}")
    return {
        "category": category,
        "action": "hold" if category == "H0" else "hike" if category[0] == "H" else "cut",
        "basis_points": 0 if category == "H0" else 25,
        "comparison": "greater" if category.endswith("26") else "equal",
        "target_contract": FED_DELTA_TARGET,
    }


def fed_decision_matches(category: str, delta_bps: int) -> bool:
    """Match a supported policy move to one mutually exclusive category."""
    fields = fed_category_fields(category)
    if isinstance(delta_bps, bool) or not isinstance(delta_bps, int) or delta_bps % 25:
        raise ValueError("Fed decision requires an integer multiple of 25 basis points")
    if fields["action"] == "hold":
        return delta_bps == 0
    signed_move = delta_bps if fields["action"] == "hike" else -delta_bps
    return signed_move > 25 if fields["comparison"] == "greater" else signed_move == 25


def _finite_decimal(value: float) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("CPI values must be finite")
    return number


def cpi_matches(threshold: float, reported_mom: float) -> bool:
    """Kalshi CPI's above strike is strict, using the published one-decimal value."""
    actual = _finite_decimal(reported_mom)
    if actual * 10 != (actual * 10).to_integral_value():
        raise ValueError("CPI settlement requires a reported one-decimal monthly value")
    return actual > _finite_decimal(threshold)


def cpi_forecast_cutoff(threshold: float) -> float:
    """Boundary in a continuous forecast for a strictly greater rounded outcome.

    Above 0.3 pays at a reported 0.4 or greater, so a continuous latent forecast
    crosses at 0.35. This is a pricing continuity correction, never a method
    for reconstructing settlement from revised index levels.
    """
    lower_bin = (_finite_decimal(threshold) * 10).to_integral_value(rounding=ROUND_FLOOR)
    return float((lower_bin + Decimal("0.5")) / 10)
