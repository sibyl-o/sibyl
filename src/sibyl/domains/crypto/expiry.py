"""When a Kalshi crypto contract settles — the one answer the feature vector and
the pricer share.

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
   that ticker, which is ``close_time`` exactly. Both keys are set for every
   EXPIRY-BEARING ticker form — the numeric and the alpha branches. The
   parser's third branch, the generic ``KX(BTC|ETH|SOL|AVAX)-<anything>``
   fallback, also returns metadata, with ``contract_type="generic"`` and no
   ``expiry_*`` keys at all; that shape takes the ``None`` path below, not the
   stand-in.

``close_time`` is the instant this module targets, not ``expected_expiration_time``
(``2026-09-17T21:05:00Z`` on the same object). The venue samples its index in
the sixty seconds BEFORE ``close_time`` and the extra five minutes are
settlement processing, so the payoff is decided at ``close_time``. For a
median true horizon of 24.9 minutes that choice is worth ~20%, which is why it
is stated rather than assumed.

What this module replaces
-------------------------

``datetime(year, month, day, 23, 59, 59, tzinfo=UTC)``, written twice
(``features/extractor.py`` in the trained feature vector,
``execution/price_feed.py`` in the paper price feed). Two OTHER readers of the
same keys still build their own instant and are not routed here:
``execution/crypto_bracket_fields.py::crypto_horizon_bucket`` (which does read
the hour, so it does not carry this defect) and
``contract_matcher.kalshi_to_canonical`` (which uses the UTC day as the
contract's day, and so names the wrong venue day for the 17.1% above). That expression reads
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


def _as_int(value: object) -> int | None:
    """An exact integer, or ``None``. A bool is not an integer here.

    ``int()`` alone TRUNCATES — ``int(21.9)`` is ``21`` — so a corrupted
    ``expiry_hour_utc`` of ``21.9`` would become a confident 21:00:00Z. This
    module's whole position is that a plausible instant built from bad input is
    worse than no instant, so a non-integral value is refused, not floored.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        as_int = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return as_int if as_int == value else None


def _end_of_unresolved_day(year: int, month: int, day: int) -> _dt.datetime | None:
    """Close an expiry day whose hour was never resolved.

    Named, not implied: ``Basis.INTERNAL_UTC``. Returns ``None`` rather than a
    substitute when the day itself is not a real date. ``OverflowError`` is
    caught beside ``ValueError`` because ``day_bounds`` steps one day past
    ``day`` to reach the exclusive end, which overflows on ``9999-12-31``.
    """
    try:
        d = _dt.date(year, month, day)
        _, end = day_bounds(d, SYNTHETIC_BASIS)
    except (ValueError, OverflowError):
        return None
    return end - _LAST_SECOND


def contract_expiry(extra: dict[str, Any]) -> _dt.datetime | None:
    """The UTC instant a crypto contract settles, or ``None`` if unknowable.

    ``extra`` is a :class:`~sibyl.domains.base.ContractMetadata` ``extra`` dict.

    ``None`` — never a substitute date — whenever any expiry field is present
    but unusable. A fabricated expiry is the silencing failure: it makes an
    unparseable contract look like a well-specified one with a plausible
    horizon, and nothing downstream can tell the two apart.

    The end-of-day stand-in is reached on exactly ONE shape: both hour keys
    ABSENT, which is the synthetic training/backtest metadata that no venue
    issued. A venue row whose hour arrived corrupted must not be given the same
    instant as a synthetic row that never had one — that is the 28.5x error
    this module exists to remove, wearing a different hat.
    """
    year = _as_int(extra.get("expiry_year"))
    month = _as_int(extra.get("expiry_month"))
    day = _as_int(extra.get("expiry_day"))
    if year is None or month is None or day is None:
        return None

    has_hour = "expiry_hour_utc" in extra and extra["expiry_hour_utc"] is not None
    has_minute = "expiry_minute_utc" in extra and extra["expiry_minute_utc"] is not None
    if not has_hour and not has_minute:
        # No venue behind this contract — synthetic training/backtest metadata.
        return _end_of_unresolved_day(year, month, day)

    hour = _as_int(extra.get("expiry_hour_utc"))
    minute = _as_int(extra.get("expiry_minute_utc"))
    if hour is None or minute is None:
        # Half an hour, or an hour that is not a number. The DAY is real and the
        # INSTANT is not, so the instant is what we refuse.
        return None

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

    A naive ``as_of`` is ASSUMED to be UTC — the convention
    ``_implied_prior_features`` already carried, kept rather than tightened
    because it sits inside ``extract()``, where a raise would take the whole
    feature vector down for a parquet with tz-naive timestamps. The assumption
    is the caller's to honour; this function cannot check it. A tz-aware
    ``as_of`` is CONVERTED, never relabelled, and a degenerate ``tzinfo`` whose
    ``utcoffset`` is ``None`` is treated as naive rather than left to raise
    ``TypeError`` inside the subtraction.
    """
    expiry = contract_expiry(extra)
    if expiry is None:
        return None
    aware = as_of.tzinfo is not None and as_of.tzinfo.utcoffset(as_of) is not None
    ref = as_of if aware else as_of.replace(tzinfo=_dt.UTC)
    return max(0.0, (expiry - ref).total_seconds()) / 86400.0
