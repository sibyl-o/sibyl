"""What the venue settles an economics contract ON: its terms, not our proxy for them.

Read from Kalshi's own market records on 2026-10-12 (public ``trade-api/v2``):

* ``KXCPI-26SEP-T0.2``: strike_type ``greater``, floor_strike 0.2. "If the Consumer
  Price Index (CPI) increases by more than 0.2% (single-decimal) …"; "the Expiration
  Value is the single-decimal value published at the Source Agency".
* ``KXGDP-26OCT30-T2.0``: ``greater``, 2. "If real GDP (as measured by the BEA's
  seasonally adjusted and annualized Advance Estimate) increases by more than 2.0 …";
  "the Expiration Value is the one-decimal value published by the BEA".
* ``KXPAYROLLS-26OCT-T50000``: ``greater``, 50000. "… is above 50000 as reported by the
  Bureau of Labor Statistics Monthly Employment Situation Report for the month …".
* ``KXRATECUTCOUNT-26DEC31-T2``: ``between``, floor_strike = cap_strike = 2, "Exactly 2
  cuts". Every ``-T{N}`` of the series is a point, not a tail.

So a ``-T`` strike is STRICT and is tested on the PUBLISHED (rounded) value. Before
2026-10-12 the settler compared the unrounded value with ``>=``, and the venue disagreed:
``KXGDP-26JUL30-T1.5`` finalized ``no`` with expiration_value ``1.5``, while this repo
recorded YES (1.50015 >= 1.5).

What this module cannot fix, stated so nobody reads it as fixed:

* Vintage. The venue settles on the FIRST print (the advance GDP estimate; that month's
  Employment Situation report). The settler reads whatever FRED vintage is in the
  parquet, so a settle that runs after a revision scores the revised number.
* Agency arithmetic. The CPI change is computed here from FRED's three-decimal
  CPIAUCSL indexes; whether BLS divides those or unrounded internal indexes is not
  verified. BEA computes GDP growth from unrounded chained dollars, while GDPC1 is
  rounded. A computed value within a hair of a rounding edge can still round
  differently from the agency's. The venue's expiration_value is the only exact oracle.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal

# Decimal places of the value the source agency publishes and the venue settles on, in
# the unit the parser gives the threshold: CPI and GDP in percent, payrolls in thousands
# of jobs (the parser divides the raw strike by 1000; PAYEMS is in thousands).
PUBLISHED_DECIMALS: dict[str, int] = {"cpi": 1, "gdp": 1, "payrolls": 0}

# Contract types whose ``-T{N}`` strike is the point N ("Exactly N"), not a tail.
POINT_STRIKE_TYPES: frozenset[str] = frozenset({"rate_cuts"})

# The quantity each SERIES settles on, as a target unit. A model must price a contract
# only with paths that declare this same unit (``EconomicsPredictionModel`` refuses
# otherwise). Only series whose settlement quantity was read from the venue's own terms
# are listed; an unlisted series is not gated by unit.
#
# * ``KXCPI``: "increases by more than 0.2% (single-decimal) in October 2026", i.e. the
#   month-over-month change in percent (stored ``venue_rules_primary`` for AUG and OCT
#   T0.1/T0.2/T0.3; AUG finalized at expiration_value 0.4; ``configs/paper_economics.toml``
#   labels the block "CPI MoM"; ``published_cpi_change`` computes this quantity).
SERIES_SETTLEMENT_UNIT: dict[str, str] = {"KXCPI": "cpi_mom_pct"}


def series_ticker(contract_id: str) -> str:
    """The series part of a Kalshi ticker: ``KXCPI-26OCT-T0.2`` -> ``KXCPI``."""
    return contract_id.strip().upper().split("-", 1)[0]


def settlement_unit(contract_id: str) -> str | None:
    """The unit the contract's series settles on, or None when it is not declared."""
    return SERIES_SETTLEMENT_UNIT.get(series_ticker(contract_id))


def published_value(contract_type: str, value: float) -> float:
    """``value`` rounded half-up to the precision the agency publishes.

    A type without a published precision, and a non-finite value, are returned
    unchanged. ``contract_type`` is matched case-insensitively, so the model's
    ``indicator`` (``"CPI"``) works too. ``float()`` first, so a NumPy scalar (whose
    NumPy-2 ``repr`` is ``np.float64(…)``) is accepted.
    """
    value = float(value)
    places = PUBLISHED_DECIMALS.get(contract_type.lower())
    if places is None or not math.isfinite(value):
        return value
    quantum = Decimal(1).scaleb(-places)
    return float(Decimal(repr(value)).quantize(quantum, rounding=ROUND_HALF_UP))


def published_cpi_change(curr_index: float, prev_index: float) -> float:
    """The month-over-month CPI change in percent, rounded half-up to one decimal.

    The settler's only input is FRED's CPIAUCSL, which carries three-decimal indexes,
    and it rebuilds the prior index as ``curr - change`` in floats (279.99999999999994
    for 280.000). Re-quantizing to three decimals recovers the exact indexes and is the
    identity on any genuine CPIAUCSL value; dividing in ``Decimal`` then keeps an exact
    tie a tie: 280.000 -> 280.700 is +0.25% and publishes as 0.3, where the float
    quotient 0.24999999999999592 would publish 0.2. Whether BLS divides these
    three-decimal indexes or its unrounded internal ones is not verified here (a 2006
    BLS notice was cited for the former in review); the venue's expiration_value is
    the only exact oracle. A non-finite input, or a prior index that quantizes to zero,
    returns NaN; the settler skips a non-finite value rather than settle on it (a NaN
    compares False, which would read as a NO verdict).
    """
    if not (math.isfinite(curr_index) and math.isfinite(prev_index)):
        return math.nan
    index_quantum = Decimal("0.001")
    curr = Decimal(repr(float(curr_index))).quantize(index_quantum, rounding=ROUND_HALF_UP)
    prev = Decimal(repr(float(prev_index))).quantize(index_quantum, rounding=ROUND_HALF_UP)
    if prev == 0:
        return math.nan
    change = (curr - prev) / prev * 100
    return float(change.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def venue_outcome(
    contract_type: str, direction: str | None, threshold: float, actual: float
) -> bool:
    """Whether the venue settles the contract YES, given the observed ``actual``.

    A point strike is YES only at exactly N. Otherwise the published value must be
    strictly above the strike (``greater``), or strictly below it for a ``below``
    contract (``less``).
    """
    key = contract_type.lower()
    if key in POINT_STRIKE_TYPES:
        return actual == threshold
    published = published_value(key, actual)
    if direction == "below":
        return published < threshold
    return published > threshold


def pricing_threshold(contract_type: str, direction: str | None, threshold: float) -> float:
    """The cut-point on the UNROUNDED value that matches the venue's test.

    Half-up rounding to a grid with step ``u`` gives ``round(x) > t`` exactly when
    ``x >= t + u/2``, and ``round(x) < t`` exactly when ``x < t - u/2``, for a strike
    ``t`` on the grid. A continuous model therefore prices the venue's event at the
    shifted threshold. The cut-point is computed in ``Decimal`` so ``0.2 - 0.05`` is
    0.15, not 0.15000000000000002. A type without a published precision is returned
    unchanged.

    One point is excluded: ``ROUND_HALF_UP`` rounds a tie AWAY from zero, so at a
    NEGATIVE midpoint (``x = -0.05``) the two sides disagree on that single value. No
    listed strike reaches it (the parser's strike pattern has no sign), and a
    continuous model puts no mass on one point.
    """
    places = PUBLISHED_DECIMALS.get(contract_type.lower())
    if places is None:
        return threshold
    half_unit = Decimal(1).scaleb(-places) / 2
    strike = Decimal(repr(float(threshold)))
    return float(strike - half_unit if direction == "below" else strike + half_unit)
