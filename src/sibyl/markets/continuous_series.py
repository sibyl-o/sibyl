"""Roll-adjusted continuous price series for futures families.

Strategies like time-series momentum (TSMOM) need a single price history
per family that spans multiple contracts. A naive concatenation has
discontinuities at roll dates — when contract M26 settles at 5278.00 and
contract U26 settles at 5285.00 (because U26 includes 3 more months of
expected dividends and risk premium), the price "jumps" by $7 even though
no economic event occurred. Trading models read those jumps as signal
and trade them, which is wrong.

The standard fix is *back-adjustment*: at each roll date, shift the
historical prices of all earlier contracts by the spread between the
old and new contract's prices on the roll date. The result is a series
where the most recent contract's prices are unchanged and all earlier
prices have been shifted to match. Reference: Robert Carver,
*Systematic Trading*, ch. 16.

Two adjustment methods are supported:

* **back_adjusted** (additive): prior_prices += (new_settle - old_settle).
  Preserves price *differences*, so a momentum signal computed on
  rolling differences is unbiased. This is the default and what most
  CTAs use.

* **ratio_adjusted** (multiplicative): prior_prices *= (new_settle / old_settle).
  Preserves *returns*, so log-return calculations are exact. Better for
  strategies that compute compounded returns. Less common at retail.

* **unadjusted**: pure concatenation, no roll adjustment. Used only for
  testing or for strategies that explicitly want roll discontinuities
  as signal (rare).

The builder is pure-function: it takes a list of `(date, contract_month, settle_cents)`
observations and returns a list of `(date, adjusted_settle_cents)` for the
continuous series. Roll dates are detected as the first date on which a
new contract appears in the input (the caller — typically the price-data
fetcher — is responsible for ordering rows by date).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from typing import Literal

logger = logging.getLogger(__name__)


AdjustmentMethod = Literal["back_adjusted", "ratio_adjusted", "unadjusted"]


@dataclass(frozen=True)
class ContractObservation:
    """A single (date, contract, settle) triple — one row of the futures
    settlement history. Multiple contracts on the same date are allowed
    (the back-month observations are ignored for the front-month series
    but used to compute the roll spread).
    """

    observation_date: date
    contract_month: str  # e.g. "M26", "U26"
    settle_cents: int


@dataclass(frozen=True)
class ContinuousPoint:
    """One point on the continuous series — date plus the roll-adjusted
    price. The ``raw_settle_cents`` field carries the unadjusted price for
    the contract that was front-month on this date, useful for diagnostics
    and for callers that want to know which contract was actually trading.
    """

    observation_date: date
    adjusted_settle_cents: int
    raw_settle_cents: int
    front_month: str


def build_continuous_series(
    observations: list[ContractObservation],
    method: AdjustmentMethod = "back_adjusted",
) -> list[ContinuousPoint]:
    """Build a roll-adjusted continuous price series for one futures family.

    The input is a date-ordered list of contract observations. On each
    date the *front month* is determined as the contract with the
    earliest expiry (resolved heuristically from the contract_month code
    — caller can pre-sort if needed). The continuous series follows the
    front month from the start of the input through every roll.

    Roll detection: a "roll" happens on the first date where the
    front-month contract changes from the previous date. The adjustment
    computes the spread between the new front-month and the old
    front-month on that day, and applies it backwards to all prior
    points in the series so the chained series is continuous.

    Returns:
        Date-ordered list of ContinuousPoint, one per *unique* date in the
        input. Adjusted prices are integer cents (rounding applied per roll).
    """
    if not observations:
        return []
    if method == "unadjusted":
        return _unadjusted(observations)

    # Group observations by date, preserving input order
    by_date: dict[date, list[ContractObservation]] = {}
    for obs in observations:
        by_date.setdefault(obs.observation_date, []).append(obs)

    sorted_dates = sorted(by_date.keys())

    # Walk dates forward, tracking the current front-month contract.
    # The front-month is the contract with the earliest implied expiry
    # ordering — for a CME H/M/U/Z cycle this is just the lexically-smallest
    # combined (year, month_code) tuple. We pre-rank by parsing the suffix.
    series: list[ContinuousPoint] = []
    current_front: str | None = None
    cumulative_adjustment_cents = 0  # additive
    cumulative_adjustment_ratio = 1.0  # multiplicative

    for d in sorted_dates:
        rows = by_date[d]
        # Determine front-month: lowest expiry ordering among contracts on this date
        ranked = sorted(rows, key=lambda r: _rank_contract_month(r.contract_month))
        front = ranked[0]

        if current_front is None:
            current_front = front.contract_month
        elif front.contract_month != current_front:
            # Roll detected — compute spread on a shared date if possible.
            # Look for both the old front and the new front on the previous
            # observation date. If only one is present, fall back to the
            # current date's snapshot of the old contract.
            spread = _compute_roll_spread(
                rows=rows,
                old_front=current_front,
                new_front=front.contract_month,
                prior_date_rows=by_date[sorted_dates[sorted_dates.index(d) - 1]]
                if sorted_dates.index(d) > 0
                else [],
                method=method,
            )
            if method == "back_adjusted":
                cumulative_adjustment_cents += spread.cents
                # Retroactively adjust prior points so the series stays continuous
                series = [
                    ContinuousPoint(
                        observation_date=p.observation_date,
                        adjusted_settle_cents=p.adjusted_settle_cents + spread.cents,
                        raw_settle_cents=p.raw_settle_cents,
                        front_month=p.front_month,
                    )
                    for p in series
                ]
            else:  # ratio_adjusted
                cumulative_adjustment_ratio *= spread.ratio
                series = [
                    ContinuousPoint(
                        observation_date=p.observation_date,
                        adjusted_settle_cents=round(p.adjusted_settle_cents * spread.ratio),
                        raw_settle_cents=p.raw_settle_cents,
                        front_month=p.front_month,
                    )
                    for p in series
                ]
            current_front = front.contract_month

        series.append(
            ContinuousPoint(
                observation_date=d,
                adjusted_settle_cents=front.settle_cents,
                raw_settle_cents=front.settle_cents,
                front_month=front.contract_month,
            )
        )

    return series


def _unadjusted(observations: list[ContractObservation]) -> list[ContinuousPoint]:
    """Pure concatenation — front-month price per date, no roll adjustment."""
    by_date: dict[date, list[ContractObservation]] = {}
    for obs in observations:
        by_date.setdefault(obs.observation_date, []).append(obs)
    out: list[ContinuousPoint] = []
    for d in sorted(by_date.keys()):
        rows = sorted(by_date[d], key=lambda r: _rank_contract_month(r.contract_month))
        front = rows[0]
        out.append(
            ContinuousPoint(
                observation_date=d,
                adjusted_settle_cents=front.settle_cents,
                raw_settle_cents=front.settle_cents,
                front_month=front.contract_month,
            )
        )
    return out


@dataclass(frozen=True)
class _RollSpread:
    cents: int  # additive shift for back-adjusted method
    ratio: float  # multiplicative for ratio-adjusted method


def _compute_roll_spread(
    rows: list[ContractObservation],
    old_front: str,
    new_front: str,
    prior_date_rows: list[ContractObservation],
    method: AdjustmentMethod,
) -> _RollSpread:
    """Compute the price spread between old front and new front contracts.

    Priority for choosing the snapshot:
      1. Both contracts on today's date (shared-today snapshot).
      2. Both contracts on the prior observation date (shared-prior snapshot).
         This is the typical case at retail data granularity — the last
         day both contracts traded together is one day before the
         front-month flip is detected.
      3. Cross-day fallback: old_front from prior, new_front from today.
         Used only when shared snapshots aren't available.
      4. Zero adjustment + warning if no usable pair is found.

    The shared-prior path is the ground truth for the back-adjustment
    convention: the adjustment encodes "how much higher is the new
    contract priced *for the same trading day*" — a cross-day spread
    contaminates this with one day of price drift.
    """
    by_month_today = {r.contract_month: r.settle_cents for r in rows}
    by_month_prior = {r.contract_month: r.settle_cents for r in prior_date_rows}

    if old_front in by_month_today and new_front in by_month_today:
        old_p = by_month_today[old_front]
        new_p = by_month_today[new_front]
    elif old_front in by_month_prior and new_front in by_month_prior:
        old_p = by_month_prior[old_front]
        new_p = by_month_prior[new_front]
    elif old_front in by_month_prior and new_front in by_month_today:
        old_p = by_month_prior[old_front]
        new_p = by_month_today[new_front]
    else:
        logger.warning(
            "Continuous series: roll from %s to %s could not compute spread "
            "(no usable snapshot of both contracts). Using zero adjustment.",
            old_front,
            new_front,
        )
        return _RollSpread(cents=0, ratio=1.0)

    if method == "back_adjusted":
        # Additive: shift prior prices upward by (new - old) so the chain is continuous
        return _RollSpread(cents=new_p - old_p, ratio=1.0)
    # ratio_adjusted: multiplicative
    if old_p == 0:
        return _RollSpread(cents=0, ratio=1.0)
    return _RollSpread(cents=0, ratio=new_p / old_p)


# CME month code → ordinal so we can sort contracts within a year.
_MONTH_CODE_ORDER = {
    "F": 1,
    "G": 2,
    "H": 3,
    "J": 4,
    "K": 5,
    "M": 6,
    "N": 7,
    "Q": 8,
    "U": 9,
    "V": 10,
    "X": 11,
    "Z": 12,
}


def _rank_contract_month(contract_month: str) -> tuple[int, int]:
    """Return a (year, month_ordinal) tuple usable as a sort key.

    Accepts the 3-character CME suffix format (e.g. ``M26`` = June 2026,
    ``Z25`` = December 2025). Unparseable values are sorted to the end
    via a sentinel so they don't appear as front-month accidentally.
    """
    if len(contract_month) < 2 or contract_month[0] not in _MONTH_CODE_ORDER:
        return (9999, 99)
    code = contract_month[0]
    try:
        year = int(contract_month[1:])
    except ValueError:
        return (9999, 99)
    return (year, _MONTH_CODE_ORDER[code])


def annualized_return(
    series: list[ContinuousPoint],
    lookback_days: int = 252,
) -> float | None:
    """Compute annualized return over the trailing ``lookback_days`` days.

    Used as the TSMOM signal: positive return → long, negative → short.
    Falls back to None when the series is shorter than ``lookback_days``.

    Note: lookback is in *observations*, not calendar days — for daily
    settle data a 252-observation lookback approximates 1 trading year.
    """
    if len(series) < lookback_days + 1:
        return None
    today = series[-1].adjusted_settle_cents
    earlier = series[-lookback_days - 1].adjusted_settle_cents
    if earlier == 0:
        return None
    raw = today / earlier - 1.0
    return raw * (252.0 / lookback_days)
