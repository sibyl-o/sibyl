"""Regime tagger — short labels for the trading-time context.

A regime is *what kind of moment in the market this is*. Phase 3 uses it
to ask "do conditioned-with-lessons trades outperform unconditioned ones
*in the same regime*?" — a global average is too coarse.

The tagger here is intentionally minimal: it produces stable string
labels from a (timestamp, domain) pair, no market-data lookup. Adding
volatility regime (e.g. ``"vix-high"``) is a follow-up that needs the
VIX/realized-vol pipeline; for now operators get coarse-but-stable
tags they can group by.

Sample tags::

    equities/2026-05-04T10:30 ET → "rth:weekday"
    crypto/2026-05-04T03:00 UTC  → "asia:weekday"
    crypto/2026-05-05T20:00 UTC  → "us:weekend"
    nfl/2026-09-08T13:00 ET      → "default:weekday"

Format is always ``"<session>:<day_class>"`` so consumers can split on
``":"`` without surprise.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _day_class(dt_utc: datetime) -> str:
    """Weekday or weekend — using NY local date so a Sunday-night Asia
    open isn't misclassified."""
    weekday = dt_utc.astimezone(ET).weekday()
    return "weekend" if weekday >= 5 else "weekday"


def _equities_session(dt_utc: datetime) -> str:
    """Map a UTC timestamp to the NYSE session label.

    Weekends in NY → ``"closed"`` regardless of the hour. The whole
    point of "rth" is the market being open, so a Sunday 12:00 ET
    must not get tagged "rth" just because the time-of-day matches.

    closed:        outside 04:00–20:00 ET, or any NY weekend
    premarket:     04:00–09:29:59 ET (weekday)
    rth:           09:30–15:59:59 ET (weekday)
    afterhours:    16:00–19:59:59 ET (weekday)
    """
    et = dt_utc.astimezone(ET)
    if et.weekday() >= 5:
        return "closed"
    minutes = et.hour * 60 + et.minute
    if minutes < 240 or minutes >= 1200:  # < 04:00 or >= 20:00
        return "closed"
    if minutes < 570:  # < 09:30
        return "premarket"
    if minutes < 960:  # < 16:00
        return "rth"
    return "afterhours"


def _crypto_session(dt_utc: datetime) -> str:
    """Crypto is 24/7 — use UTC hour buckets aligned with rough
    geographic flow (asia / europe / us)."""
    h = dt_utc.hour
    if h < 8:
        return "asia"
    if h < 16:
        return "europe"
    return "us"


_DOMAIN_SESSION_FN = {
    "equities": _equities_session,
    "crypto": _crypto_session,
}


def regime_tag(ts: datetime, domain: str) -> str:
    """Return ``"<session>:<day_class>"`` for a (timestamp, domain) pair.

    ``ts`` is normalized to UTC if naive. Unknown domains produce
    ``"default:<day_class>"`` so attribution queries always have a
    non-null tag to group by.
    """
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    else:
        ts = ts.astimezone(UTC)
    session_fn = _DOMAIN_SESSION_FN.get(domain)
    session = session_fn(ts) if session_fn else "default"
    return f"{session}:{_day_class(ts)}"


def now_tag(domain: str) -> str:
    """Convenience: regime tag for the current moment."""
    return regime_tag(datetime.now(UTC), domain)
