"""When a Kalshi crypto contract settles — the one place that question is answered.

The venue rule, quoted from Kalshi's own market object for
``KXBTC-26SEP1717-T85249.99`` (public read of
``api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC``,
fetched 2026-09-16)::

    "ticker":       "KXBTC-26SEP1717-T85249.99"
    "close_time":   "2026-09-17T21:00:00Z"
    "rules_primary": "If the simple average of the sixty seconds of CF
                      Benchmarks' Bitcoin Real-Time Index (BRTI) before 5 PM
                      EDT is above 85249.99 at 5 PM EDT on Sep 17, 2026, then
                      the market resolves to Yes."

Three facts follow from that one object, and they are the whole of this module:

1. The trailing ``17`` in the ticker is an **Eastern wall-clock hour**, and the
   settlement instant is stated in Eastern wall-clock time — ``5 PM EDT``. The
   contract's calendar is therefore :attr:`sibyl.civil.Basis.KALSHI_ET`, whose
   docstring already names this case ("Kalshi contract days ... whose venue
   settles on the US Eastern civil day"). It is never the UTC civil day: 17.1%
   of the recorded crypto ledger (319,912 of 1,875,551 rows, measured on gmk
   2026-09-16) carries an ET hour of 20-23, where the UTC day is the day AFTER
   the venue's own.
2. The settlement instant is an **hour**, not an end of day. Kalshi runs one
   crypto event per ET hour — all 24 hours appear in the ledger — so
   "end of the contract's day" is not an approximation of the expiry, it is a
   different quantity that is wrong by up to 24 hours.
3. :meth:`CryptoContractParser._make_metadata` already resolves that instant
   (ET -> UTC, DST-aware) and stores it as ``expiry_hour_utc`` /
   ``expiry_minute_utc`` beside the UTC ``expiry_year/month/day``. Verified
   against the object above: the parser returns ``2026-09-17T21:00:00Z`` for
   that ticker, which is ``close_time`` exactly. The keys are set
   **unconditionally** for every ticker the parser recognises, so a real venue
   contract never reaches the stand-in below.

What this module replaces
-------------------------

``datetime(year, month, day, 23, 59, 59, tzinfo=UTC)``, written twice
(``features/extractor.py`` in the trained feature vector,
``execution/price_feed.py`` in the paper price feed). That expression reads
three of the five expiry keys and silently discards the two that carry the
hour, so it answers "the end of some UTC day" to a question about an Eastern
hour. Measured on gmk 2026-09-16 over all 1,875,551 recorded crypto rows: it
disagreed with the venue's settlement instant on **every one of them**, by a
median factor of 28.5x on ``tte_days``, and it reported a positive time to
expiry for **84,166 rows whose contract had already settled**.

The stand-in that remains
-------------------------

Synthetic training and backtest metadata (``training/sample_generation.py``,
``backtest.py``, ``dist_training.py``) describes "a contract ``days`` days from
``as_of``" and carries no hour, because there is no venue behind it. For those
rows the day is closed at the end of the :attr:`~sibyl.civil.Basis.INTERNAL_UTC`
day — civil.py's own words for that member are "an internal accounting window
with no venue behind it ... UTC is a *choice* here, declared rather than
inherited", which is exactly this case. The instant is byte-identical to what
those paths have always produced, so existing trained artifacts stay
comparable; what changes is that the calendar is now named instead of implied.

Note the direction. ``civil_day()`` narrows an instant to a day and is the
wrong primitive here: the stand-in goes the other way, widening a day into an
instant, and civil.py says that is what ``day_bounds()`` is for — "the only
sanctioned way to compare a civil day against instants: widen the day into an
interval rather than narrowing the instant into a day. Narrowing is where a
basis gets dropped."
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Final

from sibyl.civil import Basis, day_bounds

__all__ = ["SYNTHETIC_BASIS", "VENUE_BASIS", "contract_expiry", "time_to_expiry_days"]

#: The calendar a Kalshi crypto contract belongs to. See the module docstring
#: for the venue object this is read from.
VENUE_BASIS: Final = Basis.KALSHI_ET

#: The calendar used to close the day of a synthetic contract that no venue
#: issued — training/backtest metadata with no resolved hour.
SYNTHETIC_BASIS: Final = Basis.INTERNAL_UTC

# The historical end-of-day convention these call sites have always used is the
# last whole second of the day, not the exclusive upper bound `day_bounds`
# returns. Kept so synthetic training rows are byte-identical to every artifact
# trained before this module existed.
_LAST_SECOND: Final = _dt.timedelta(seconds=1)


def _end_of_unresolved_day(year: int, month: int, day: int) -> _dt.datetime | None:
    """Close an expiry day whose hour was never resolved.

    Named, not implied: ``Basis.INTERNAL_UTC``. Returns ``None`` rather than a
    substitute when the day itself is not a real date.
    """
    try:
        d = _dt.date(year, month, day)
    except ValueError:
        return None
    _, end = day_bounds(d, SYNTHETIC_BASIS)
    return end - _LAST_SECOND


def contract_expiry(extra: dict[str, Any]) -> _dt.datetime | None:
    """The UTC instant a crypto contract settles, or ``None`` if unknowable.

    ``extra`` is a :class:`~sibyl.domains.base.ContractMetadata` ``extra`` dict.

    ``None`` — never a substitute date — when ``expiry_year/month/day`` are
    absent or do not form a real date. A fabricated expiry is the silencing
    failure: it makes an unparseable contract look like a well-specified one
    with a plausible horizon, and nothing downstream can tell the two apart.
    """
    year = extra.get("expiry_year")
    month = extra.get("expiry_month")
    day = extra.get("expiry_day")
    if year is None or month is None or day is None:
        return None

    try:
        year, month, day = int(year), int(month), int(day)
    except (TypeError, ValueError):
        return None

    hour = extra.get("expiry_hour_utc")
    minute = extra.get("expiry_minute_utc")
    if hour is None or minute is None:
        # No venue behind this contract — synthetic training/backtest metadata.
        return _end_of_unresolved_day(year, month, day)

    try:
        hour, minute = int(hour), int(minute)
    except (TypeError, ValueError):
        return _end_of_unresolved_day(year, month, day)

    # 23:59 is the parser's own placeholder for a ticker that carries no hour
    # (the numeric KXBTC-YYMMDD form). Close it on the same whole second the
    # unresolved-day branch uses; a resolved venue hour lands exactly on the
    # minute, matching Kalshi's `close_time`.
    second = 59 if (hour == 23 and minute == 59) else 0
    try:
        return _dt.datetime(year, month, day, hour, minute, second, tzinfo=_dt.UTC)
    except ValueError:
        return None


def time_to_expiry_days(extra: dict[str, Any], as_of: _dt.datetime) -> float | None:
    """Days from ``as_of`` to settlement, clamped at 0. ``None`` if unknowable.

    A naive ``as_of`` is read as UTC, matching every caller in this tree.
    """
    expiry = contract_expiry(extra)
    if expiry is None:
        return None
    ref = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=_dt.UTC)
    return max(0.0, (expiry - ref).total_seconds()) / 86400.0
