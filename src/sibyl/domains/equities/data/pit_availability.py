"""Point-in-time availability dating for fundamentals.

Fundamentals become tradable only *after* their SEC filing is public — not on
the fiscal period-end date. FMP's raw statements (``/income-statement`` etc.)
carry ``acceptedDate`` (the SEC acceptance timestamp); the derived ``/ratios``
and ``/key-metrics`` endpoints carry only the period-end. Keying the PIT walker
on period-end therefore leaks ~30-90 days of look-ahead into every equities
backtest and training run.

``available_date_with_source`` maps a filing to the first NYSE session on which
its numbers could actually be used, AND says where that date came from:

* A vendor ``acceptedDate`` strictly after the period end → the **next** trading
  session after it (a filing accepted at 16:05 ET is not tradable at that day's
  close; next-session is conservative and never leaks). Provenance ``vendor``.
* Anything else — no vendor date, or one that is merely the period end again
  (FMP synthesizes those for pre-EDGAR history) → ``period_end + a conservative
  form-aware lag`` (the outer SEC deadline, so the fallback never leaks), rolled
  to the next session. Provenance ``assumed_lag``.
* Nothing parseable → a far-future sentinel, provenance ``fail_closed``.

Storing the provenance is not decoration: an availability axis invented without
one is the same look-ahead defect wearing different clothes.

The primary path is to *propagate* a real ``acceptedDate`` from the raw
statements to the derived ratio rows via the shared period-end, so the fallback
fires only for rows with no matching statement. Note that the PRIMARY production
fundamentals lane is Finnhub, whose ``series.quarterly`` entries carry no filing
date at all — every Finnhub row is an honest ``assumed_lag``.

The read side (``fundamentals_pit_column`` / ``filter_available`` /
``latest_available``) is shared by the training assembly, the extractor and the
serve-time plugin, so all three key on the same column by construction.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from sibyl.trading.festina.nyse_calendar import is_trading_day

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

logger = logging.getLogger(__name__)

_FLAG_ENV = "SIBYL_PIT_FUNDAMENTALS"
_TRUTHY = {"1", "true", "yes", "on"}

#: Panel columns carrying the availability axis and its provenance.
AVAILABLE_DATE_COL = "available_date"
AVAILABLE_SOURCE_COL = "available_date_source"

#: ``available_date_source`` values. A stamped availability date is only as
#: trustworthy as its provenance — an assumed date is a deadline, not a fact.
SOURCE_VENDOR = "vendor"
SOURCE_ASSUMED_LAG = "assumed_lag"
SOURCE_FAIL_CLOSED = "fail_closed"

#: Far-future, pandas-safe (max Timestamp is 2262-04-11) sentinel for a row
#: whose dates are unparseable: never selected by a PIT read, so an error path
#: can never re-open the leak.
FAIL_CLOSED_SENTINEL = "2261-12-31"


def pit_fundamentals_enabled() -> bool:
    """True when the caller demands a STRICT point-in-time fundamentals read.

    The availability axis is authoritative whenever it is present in the panel —
    it does NOT need this flag (production ran with the flag unset and leaked for
    exactly that reason). What the flag adds is loudness: with it on, a panel
    that has no ``available_date`` column logs the leaky downgrade instead of
    silently falling back to the fiscal period-end.
    """
    return os.environ.get(_FLAG_ENV, "").strip().lower() in _TRUTHY


# Conservative form-aware fallback lags (calendar days), used only when no real
# acceptedDate is available. SEC filing deadlines: 10-K up to 90 days
# (non-accelerated filers — the small-cap case), 10-Q up to 45 days. We use the
# outer bound so a fallback-dated row is never available before it was public.
_FALLBACK_LAG_DAYS: dict[str, int] = {"annual": 90, "quarter": 45}
_DEFAULT_LAG_DAYS = 90


def next_trading_day(d: date) -> date:
    """Return the first NYSE session strictly after ``d``.

    Rolls forward past weekends and known NYSE holidays. For dates outside the
    calendar's holiday coverage it rolls past weekends only — a conservative,
    at-most-one-session approximation that never produces an earlier date.
    """
    d = d + timedelta(days=1)
    while not is_trading_day(d):
        d = d + timedelta(days=1)
    return d


def _coerce_date(value: object) -> date | None:
    """Parse FMP date/datetime strings (or date objects) to a plain ``date``.

    Handles ``date``/``datetime`` objects and strings of the form
    ``"2025-10-31"``, ``"2025-10-31 06:01:26"`` and ``"2025-10-31T06:01:26Z"``.
    Returns ``None`` for empty/unparseable input (fail-closed).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    if not s:
        return None
    # Keep only the date component of a timestamp.
    s = s.replace("T", " ").split(" ", 1)[0]
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def to_iso_date(value: object) -> str | None:
    """Normalise an FMP date/timestamp to a plain ``YYYY-MM-DD`` string.

    Used to build a robust join key between FMP endpoints that may format the
    same period-end differently (``"2024-12-31"`` vs ``"2024-12-31 00:00:00"``).
    Returns ``None`` for unparseable input.
    """
    d = _coerce_date(value)
    return d.isoformat() if d is not None else None


def compute_available_date(
    period_end: object,
    accepted_date: object = None,
    period_type: str = "annual",
) -> date | None:
    """First NYSE session on which a filing's fundamentals become usable.

    Priority: the next trading day after ``accepted_date`` (the real SEC
    acceptance timestamp). If ``accepted_date`` is missing/unparseable, fall
    back to ``period_end + conservative form-aware lag``, rolled to the next
    trading day. Returns ``None`` if neither input is parseable — the caller
    must then drop the row from PIT reads (fail-closed, never leak).
    """
    accepted = _coerce_date(accepted_date)
    if accepted is not None:
        return next_trading_day(accepted)

    period = _coerce_date(period_end)
    if period is None:
        return None
    lag = _FALLBACK_LAG_DAYS.get(period_type, _DEFAULT_LAG_DAYS)
    return next_trading_day(period + timedelta(days=lag))


def available_date_with_source(
    period_end: object,
    accepted_date: object = None,
    period_type: str = "annual",
) -> tuple[str, str]:
    """``(ISO available date, provenance)`` for one fundamentals row.

    The provenance half is not decoration. A vendor availability date is a
    *fact* (the SEC accepted the filing at that timestamp); an assumed one is a
    *deadline* (the filing was public by then at the latest). Storing them in
    one undifferentiated column would let a synthesized date pass as evidence —
    the same "invented axis" defect this column exists to remove.

    A vendor ``acceptedDate`` is trusted only when it is strictly AFTER the
    period end. FMP returns date-only values equal to the period end for
    pre-EDGAR history (verified 2026-08-01: AAPL FY1986 → ``1986-09-30
    00:00:00``); a company cannot file its annual report on the day its fiscal
    year closes, so those are synthesized and get the conservative lag instead.
    """
    accepted = _coerce_date(accepted_date)
    period = _coerce_date(period_end)

    if accepted is not None and (period is None or accepted > period):
        return next_trading_day(accepted).isoformat(), SOURCE_VENDOR

    if period is not None:
        lag = _FALLBACK_LAG_DAYS.get(period_type, _DEFAULT_LAG_DAYS)
        return next_trading_day(period + timedelta(days=lag)).isoformat(), SOURCE_ASSUMED_LAG

    return FAIL_CLOSED_SENTINEL, SOURCE_FAIL_CLOSED


# ── Read side ────────────────────────────────────────────────
#
# One resolver, used by BOTH the training assembly and the serve-time extractor.
# Fixing look-ahead on one side only converts it into train/serve skew.


def fundamentals_pit_column(fundamentals: pd.DataFrame) -> str:
    """Which column a point-in-time fundamentals read must key on.

    ``available_date`` whenever the panel carries it (presence is authority — no
    env flag required), else the legacy fiscal period-end, which leaks ~30-90
    days. The leaky downgrade is logged only under
    ``SIBYL_PIT_FUNDAMENTALS`` — this runs once per (ticker, date) in the
    training loop, so an unconditional warning would be millions of lines.
    """
    columns = getattr(fundamentals, "columns", ())
    if AVAILABLE_DATE_COL in columns and bool(fundamentals[AVAILABLE_DATE_COL].notna().any()):
        return AVAILABLE_DATE_COL
    if pit_fundamentals_enabled():
        logger.warning(
            "SIBYL_PIT_FUNDAMENTALS is on but %r is missing/empty — these "
            "fundamentals predate the availability axis; falling back to the "
            "fiscal period-end (LEAKY). Re-ingest to enforce PIT.",
            AVAILABLE_DATE_COL,
        )
    return "date"


def _as_utc(values: pd.Series) -> pd.Series:
    """Coerce a date column (ISO strings or datetimes) to UTC timestamps.

    Unparseable values become ``NaT``, which every ``<= as_of`` comparison
    rejects — a row whose availability cannot be established is withheld.
    """
    import pandas as pd

    return pd.to_datetime(values, utc=True, errors="coerce")


#: Log-once latch: the partial-axis warning below fires inside the per-(ticker,
#: date) training loop, so an unconditional warning would be millions of lines.
_partial_axis_warned = False


def _warn_partial_axis(n_unstamped: int, n_total: int) -> None:
    """Announce, once per process, that unstamped rows are being dropped.

    ``save_fundamentals`` merges rather than overwrites, so a re-ingest stamps
    only the rows the vendor returned; anything older keeps a NULL availability
    date and is withheld. That is the safe direction, but it silently shortens
    the training panel — which looks exactly like a modelling regression unless
    somebody says so out loud. Remedy: a full re-ingest (clear
    ``data/equities/fundamentals/`` first, since the merge cannot repair rows
    outside the fetch window).
    """
    global _partial_axis_warned
    if _partial_axis_warned:
        return
    _partial_axis_warned = True
    logger.warning(
        "%d/%d fundamentals rows carry no %r — withheld from point-in-time "
        "reads (never admitted on the leaky period-end). The panel is only "
        "partially back-filled; a full re-ingest restores the missing history.",
        n_unstamped,
        n_total,
        AVAILABLE_DATE_COL,
    )


def filter_available(
    fundamentals: pd.DataFrame,
    as_of: object,
    column: str | None = None,
) -> pd.DataFrame:
    """Rows knowable at ``as_of``, ordered oldest → newest by availability.

    Rows with no availability date are DROPPED, not admitted on their period-end:
    a partially back-filled panel (merge-save keeps out-of-window rows) must lose
    coverage rather than leak.
    """
    import pandas as pd

    if fundamentals is None or fundamentals.empty:
        return fundamentals

    col = column or fundamentals_pit_column(fundamentals)
    stamps = _as_utc(fundamentals[col])
    if col == AVAILABLE_DATE_COL:
        n_unstamped = int(stamps.isna().sum())
        if n_unstamped:
            _warn_partial_axis(n_unstamped, len(stamps))
    as_of_ts = pd.Timestamp(as_of)
    if as_of_ts.tzinfo is None:
        as_of_ts = as_of_ts.tz_localize("UTC")

    # Mask BEFORE ordering: NaT (unparseable/absent availability) fails the
    # comparison and is dropped, so the surviving stamps sort unambiguously.
    mask = (stamps <= as_of_ts).to_numpy()
    kept = fundamentals.loc[mask]
    if kept.empty:
        return kept
    return kept.iloc[stamps.to_numpy()[mask].argsort(kind="stable")]


def latest_available(
    fundamentals: pd.DataFrame,
    as_of: object = None,
    column: str | None = None,
) -> pd.Series | None:
    """Most recent knowable-at-``as_of`` row, or *None*.

    ``as_of=None`` means "now" — the serve-time question. It is deliberately not
    "the last row in the file": that is period-end order, which is the training
    slice's bug wearing serve-time clothes.
    """
    import pandas as pd

    if fundamentals is None or fundamentals.empty:
        return None
    when = pd.Timestamp.now(tz="UTC") if as_of is None else as_of
    rows = filter_available(fundamentals, when, column)
    if rows is None or rows.empty:
        return None
    return rows.iloc[-1]
