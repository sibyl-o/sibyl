"""Shared helpers for expanding a UW dated series into per-date signal rows.

Why this exists
---------------
The Unusual Whales per-ticker endpoints return a *daily time series* —
roughly 252 dated records per call.  The ingestion lanes used to collapse
that series into a single row stamped with *today*::

    df = pd.DataFrame([{"date": today, **signals}])

One API call bought a year of history and persisted one row, so the PIT
panel accrued at 1 row/day.  Every historical training date then saw NaN
for every UW feature, because the consumer
(``equity_feature_assembly._uw_pit_dict``) looks for the last row with
``date <= as_of`` and finds none.

The fix is to emit one row per input record keyed on that record's OWN
date and let the pre-existing merge-dedup store (``EquityDataStore._save_df``,
``drop_duplicates(keep="last")``) absorb it idempotently.  **Zero extra
API calls.**

The anti-fabrication rule
-------------------------
A record whose date is missing or unparseable must be **dropped and
counted**, never defaulted to today.  Silently stamping an undated record
with today's date manufactures history that never happened — the precise
defect class this module exists to remove.  :func:`parse_record_date` has
no "today" fallback by construction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime
from typing import Any

__all__ = ["SignalSeries", "collect_dated", "parse_record_date"]


@dataclass(frozen=True)
class SignalSeries:
    """Per-date signal rows expanded from one fetcher payload.

    Attributes:
        rows: One dict per date, newest first.  Each carries a ``"date"``
            key (``YYYY-MM-DD``) plus the lane's signal columns.
        dropped_undated: Count of input records discarded because their
            date was missing or unparseable.  Surfaced so a silent
            schema drift (e.g. UW renaming ``market_date``) shows up as a
            log line instead of an empty backfill nobody notices.
    """

    rows: list[dict[str, Any]] = field(default_factory=list)
    dropped_undated: int = 0


def parse_record_date(value: Any) -> str | None:
    """Normalize a record's date to ``YYYY-MM-DD``.

    Accepts ``date``/``datetime`` objects and ISO-8601 strings, with or
    without a time component and with a trailing ``Z``.

    Returns:
        The ``YYYY-MM-DD`` string, or *None* when the value is missing or
        unparseable.  **Never** falls back to today — see the module
        docstring.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, _date):
        return value.strftime("%Y-%m-%d")
    # Reject non-strings (ints, floats, NaN) outright: coercing them would
    # invent a date from a number that was never one.
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.strftime("%Y-%m-%d")


def collect_dated(
    records: list[dict[str, Any]],
    date_keys: tuple[str, ...] = ("date",),
) -> tuple[list[tuple[str, dict[str, Any]]], int]:
    """Pair each record with its parsed date, newest first.

    Args:
        records: Raw or normalized records from a UW fetcher.
        date_keys: Candidate date field names, tried in order.  UW is not
            consistent — greek-exposure and FTDs use ``date`` while
            short volume uses ``market_date``.

    Returns:
        ``(dated, dropped)`` where *dated* is a list of
        ``(YYYY-MM-DD, record)`` sorted newest-first and *dropped* counts
        the records with no usable date.

    Sorting newest-first is load-bearing: every ``compute_signals`` in
    this package treats index 0 as "latest" and the slice after it as
    history.  Enforcing the order here means the expansion is correct
    even if the API ever returns ascending records.
    """
    dated: list[tuple[str, dict[str, Any]]] = []
    dropped = 0
    for record in records or []:
        parsed: str | None = None
        for key in date_keys:
            parsed = parse_record_date(record.get(key))
            if parsed is not None:
                break
        if parsed is None:
            dropped += 1
            continue
        dated.append((parsed, record))

    dated.sort(key=lambda pair: pair[0], reverse=True)
    return dated, dropped
