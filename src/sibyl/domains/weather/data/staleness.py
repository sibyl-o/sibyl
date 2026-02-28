"""Forecast staleness detection — track GFS model run freshness.

GFS runs every 6 hours at 00Z, 06Z, 12Z, 18Z. Each run takes ~4 hours
to become available. A forecast fetched at 10:00 UTC might be based on
the 06Z run (fresh) or the 00Z run (6 hours old). Stale forecasts have
lower skill than fresh ones.

Usage:
    if is_stale(fetched_at=datetime(2026, 1, 15, 10, 0, tzinfo=UTC)):
        # Consider refetching or reducing confidence
        pass
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


# GFS runs at these hours UTC
_GFS_RUN_HOURS = [0, 6, 12, 18]

# Approximate delay before a GFS run becomes available (hours)
_GFS_AVAILABILITY_DELAY_H = 4.0


def latest_available_run(reference_time: datetime | None = None) -> datetime:
    """Return the most recent GFS run that should be available by now.

    Args:
        reference_time: Current time (UTC). Defaults to now.

    Returns:
        datetime of the latest available GFS model run.
    """
    now = reference_time or datetime.now(UTC)
    # Adjust back by availability delay
    adjusted = now - timedelta(hours=_GFS_AVAILABILITY_DELAY_H)

    # Find the most recent run hour at or before adjusted time
    run_hour = max(h for h in _GFS_RUN_HOURS if h <= adjusted.hour)

    return adjusted.replace(hour=run_hour, minute=0, second=0, microsecond=0)


def is_stale(
    fetched_at: datetime,
    *,
    reference_time: datetime | None = None,
    max_age_hours: float = 6.0,
) -> bool:
    """Check if a forecast is stale (a newer GFS run is available).

    Args:
        fetched_at: When the forecast was fetched (must be UTC-aware).
        reference_time: Current time for comparison. Defaults to now.
        max_age_hours: Maximum acceptable age in hours.

    Returns:
        True if forecast is older than max_age_hours.
    """
    now = reference_time or datetime.now(UTC)

    # Ensure timezone-aware comparison
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    age_hours = (now - fetched_at).total_seconds() / 3600.0
    return age_hours > max_age_hours


def hours_since_fetch(
    fetched_at: datetime,
    *,
    reference_time: datetime | None = None,
) -> float:
    """Return hours since the forecast was fetched."""
    now = reference_time or datetime.now(UTC)
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return (now - fetched_at).total_seconds() / 3600.0
