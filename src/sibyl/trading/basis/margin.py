"""src/sibyl/trading/basis/margin.py — vol-scaled IM + VM sweep + stress headroom.

Collateral-blindness fix (ADR-022 / basis_harvest Task 4):
IBKR does NOT recognise spot holdings as futures margin collateral.  A rally
against a short futures leg bleeds *cash* as variation-margin outflows even
though the spot position gains in value.  This module makes that asymmetry
explicit and computable in paper simulation.

Key functions
-------------
im_fraction(sigma_daily) → float
    Vol-scaled initial-margin fraction: max(floor, k · σ_daily · √5).
    Pre-registered constants: floor=0.25, k=4.0 (BasisHarvestConfig).

apply_vm_sweep(state, *, futures_pnl_delta_cents, now) → MarginState
    Apply one daily variation-margin cash debit/credit.
    Negative delta = cash outflow (adverse rally against short futures).
    Negative cash is legal here; debit-accrual is the ledger task's concern.

stressed_headroom_cents(state, *, im_now_cents, stress_multiplier, now) → int
    Usable cash minus stressed initial margin.  Negative ⇒ the position
    planner must queue a partial unwind.

Transfer-lag semantics (``locked_until`` / ``locked_cents``)
------------------------------------------------------------
When spot is sold to free margin, the sale proceeds are locked for
``transfer_lag_hours`` (pre-registered: 24 h) before they arrive in the
futures-margin account.  The LEDGER task sets ``locked_cents`` and
``locked_until`` on the MarginState snapshot; this module only *respects*
them in ``stressed_headroom_cents`` — it never clears or mutates them.

Rounding convention
-------------------
All money values are **integer cents**.  Where conversion from float to int
is required (only in ``stressed_headroom_cents``), rounding is
**half-away-from-zero** (RHAFZ), NOT Python's built-in ``round()`` which
uses banker's rounding (round-half-to-even).  RHAFZ is implemented by
``_round_half_away`` and documented at the call site.  The difference matters
for half-cent values such as ``im_now_cents=99, stress_multiplier=1.5``
(148.5 → 149 RHAFZ, 148 banker's).

Pure module: stdlib only (math, dataclasses, datetime).
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass
from datetime import datetime

# ---------------------------------------------------------------------------
# Rounding helper
# ---------------------------------------------------------------------------


def _round_half_away(x: float) -> int:
    """Return *x* rounded to the nearest int, halves away from zero.

    This is the RHAFZ convention required by the global-constraints spec.
    Python's built-in ``round()`` uses banker's rounding (half-to-even) and
    must not be used for money values in this codebase.

    Examples
    --------
    >>> _round_half_away(148.5)
    149
    >>> _round_half_away(149.5)
    150
    >>> _round_half_away(-148.5)
    -149
    """
    if x >= 0:
        return math.floor(x + 0.5)
    return -math.floor(-x + 0.5)


# ---------------------------------------------------------------------------
# MarginState
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarginState:
    """Immutable snapshot of one sleeve's cash and margin position.

    Use ``dataclasses.replace(state, field=new_value, ...)`` to derive an
    updated snapshot (frozen dataclasses support replace out of the box).

    Attributes
    ----------
    cash_cents:
        Unencumbered cash balance in the futures-margin account (integer ¢).
        May be negative when variation-margin debits exceed available cash;
        the ledger task handles debit-accrual and top-up.
    im_reserved_cents:
        Initial margin reserved for open futures positions (integer ¢).
        Informational — maintained by the ledger task, not modified here.
    vm_paid_cumulative_cents:
        Running total of net variation-margin cash flow since inception
        (integer ¢).  Negative = net cash outflow; positive = net inflow.
    locked_until:
        When ``locked_cents`` of cash become available after a spot sale.
        ``None`` means no transfer lag is in effect.
    locked_cents:
        Cash (integer ¢) that has been pledged but not yet settled from a
        spot sale.  Excluded from usable cash while ``locked_until > now``.
        Set/cleared by the ledger task; defaults to 0.
    """

    cash_cents: int
    im_reserved_cents: int
    vm_paid_cumulative_cents: int
    locked_until: datetime | None = None
    locked_cents: int = 0


# ---------------------------------------------------------------------------
# im_fraction
# ---------------------------------------------------------------------------


def im_fraction(
    sigma_daily: float,
    *,
    floor: float = 0.25,
    k: float = 4.0,
) -> float:
    """Vol-scaled initial-margin fraction.

    Returns ``max(floor, k · sigma_daily · √5)``.

    The ``√5`` converts a 1-day volatility to a 5-day (one-week) horizon,
    matching the CME SPAN-style margin methodology.  Pre-registered constants
    per ``BasisHarvestConfig``: floor=0.25 (25 %), k=4.0.

    Parameters
    ----------
    sigma_daily:
        Daily return standard deviation (dimensionless; e.g. 0.035 = 3.5 %).
        Must be ≥ 0.
    floor:
        Minimum IM fraction regardless of vol (pre-registered: 0.25).
    k:
        Vol multiplier (pre-registered: 4.0).

    Returns
    -------
    float
        IM fraction in [floor, ∞).  Multiply by notional to get IM in cents.

    Raises
    ------
    ValueError
        If ``sigma_daily < 0`` (negative volatility is nonsensical).
    """
    if sigma_daily < 0:
        raise ValueError(
            f"sigma_daily must be >= 0 (got {sigma_daily}); negative volatility is nonsensical"
        )
    return max(floor, k * sigma_daily * math.sqrt(5))


# ---------------------------------------------------------------------------
# apply_vm_sweep
# ---------------------------------------------------------------------------


def apply_vm_sweep(
    state: MarginState,
    *,
    futures_pnl_delta_cents: int,
    now: datetime,  # noqa: ARG001 — reserved for future lock-clearance audit trail
) -> MarginState:
    """Apply one daily variation-margin cash sweep.

    Variation margin is cash-settled daily: futures losses debit the margin
    account immediately; gains credit it.  This is the primary mechanism by
    which the collateral-blindness problem manifests — a rally against a short
    futures leg drains *cash* even as the spot position appreciates.

    The ``locked_until``/``locked_cents`` fields are **not mutated** here;
    they are set and cleared exclusively by the ledger task.

    Parameters
    ----------
    state:
        Current margin snapshot.
    futures_pnl_delta_cents:
        Signed daily P&L on the futures leg (integer ¢).
        Negative = loss (cash outflow); positive = gain (cash inflow).
    now:
        Current UTC time.  Reserved for a future audit trail / lock-clearance
        pass; not used in the current implementation.

    Returns
    -------
    MarginState
        New snapshot with ``cash_cents`` and ``vm_paid_cumulative_cents``
        updated.  All other fields (including lock state) are preserved.
    """
    return dataclasses.replace(
        state,
        cash_cents=state.cash_cents + futures_pnl_delta_cents,
        vm_paid_cumulative_cents=state.vm_paid_cumulative_cents + futures_pnl_delta_cents,
    )


# ---------------------------------------------------------------------------
# stressed_headroom_cents
# ---------------------------------------------------------------------------


def stressed_headroom_cents(
    state: MarginState,
    *,
    im_now_cents: int,
    stress_multiplier: float,
    now: datetime,
) -> int:
    """Usable cash minus stressed initial margin (integer ¢).

    A negative result means the current cash position cannot absorb the
    stressed IM requirement; the position planner must queue a partial unwind
    before the next cycle.

    Transfer-lag semantics
    ~~~~~~~~~~~~~~~~~~~~~~
    If ``state.locked_until`` is set and ``state.locked_until > now``, the
    transfer lag from a recent spot sale is still in effect.  The
    ``locked_cents`` amount is excluded from usable cash because it has not
    yet arrived in the futures-margin account.  Once the deadline passes
    (``locked_until <= now``), the full cash balance is usable again.

    Rounding
    ~~~~~~~~
    ``im_now_cents * stress_multiplier`` may be non-integer (e.g. 148.5 when
    im=99 and multiplier=1.5).  The result is rounded to the nearest cent
    using **RHAFZ** (see ``_round_half_away``), not Python's built-in
    ``round()`` (banker's).

    Parameters
    ----------
    state:
        Current margin snapshot.
    im_now_cents:
        Current initial-margin requirement in cents.
    stress_multiplier:
        Factor applied to IM for stress-scenario headroom.
        Pre-registered: 2.0 (BasisHarvestConfig.margin_stress_multiplier).
    now:
        Current UTC time, used to evaluate whether ``locked_until`` is
        still in effect.

    Returns
    -------
    int
        ``usable_cash_cents - stressed_im_cents`` (may be negative).
    """
    lock_active = state.locked_until is not None and state.locked_until > now
    usable = state.cash_cents - state.locked_cents if lock_active else state.cash_cents
    stressed_im = _round_half_away(im_now_cents * stress_multiplier)
    return usable - stressed_im
