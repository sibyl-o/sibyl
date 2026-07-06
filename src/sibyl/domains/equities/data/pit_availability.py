"""Point-in-time availability dating for fundamentals.

Fundamentals become tradable only *after* their SEC filing is public — not on
the fiscal period-end date. FMP's raw statements (``/income-statement`` etc.)
carry ``acceptedDate`` (the SEC acceptance timestamp); the derived ``/ratios``
and ``/key-metrics`` endpoints carry only the period-end. Keying the PIT walker
on period-end therefore leaks ~30-90 days of look-ahead into every equities
backtest and training run.

``compute_available_date`` maps a filing to the first NYSE session on which its
numbers could actually be used:

* If ``accepted_date`` is known, availability is the **next** trading session
  after it (a filing accepted at 16:05 ET is not tradable at that day's close;
  next-session is conservative and never leaks).
* Otherwise, fall back to ``period_end + a conservative form-aware lag`` (the
  outer SEC deadline, so the fallback never leaks), rolled to the next session.

The panel-recommended primary path is to *propagate* a real ``acceptedDate``
from the raw statements to the derived ratio rows via the shared period-end,
so the fallback fires only for the rare row with no matching statement.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta

from sibyl.trading.festina.nyse_calendar import is_trading_day

_FLAG_ENV = "SIBYL_PIT_FUNDAMENTALS"
_TRUTHY = {"1", "true", "yes", "on"}


def pit_fundamentals_enabled() -> bool:
    """True when the PIT walker should filter fundamentals on ``available_date``.

    Off by default: shipping the ``available_date`` column is a no-op for the
    production read path until an operator flips ``SIBYL_PIT_FUNDAMENTALS=1``
    and retrains (removing the look-ahead lowers backtest IC — expected, not a
    regression). Old parquet without the column falls back to ``date``.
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
