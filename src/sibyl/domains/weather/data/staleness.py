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


def forecast_cycle_advantage(
    forecast_fetched_at: datetime,
    current_forecast_high_f: float,
    previous_forecast_high_f: float | None = None,
    *,
    reference_time: datetime | None = None,
    min_temp_shift_f: float = 2.0,
) -> dict[str, float]:
    """Detect if we have a GFS cycle advantage over the market.

    GFS runs every 6h. Market prices often embed the prior run. If the
    newest run shifts the forecast significantly, the market hasn't
    reacted yet — that's exploitable edge.

    Args:
        forecast_fetched_at: When our forecast was fetched (UTC).
        current_forecast_high_f: Current GFS run forecast high temp.
        previous_forecast_high_f: Prior GFS run forecast high temp (if known).
        reference_time: Current time (UTC). Defaults to now.
        min_temp_shift_f: Minimum forecast shift (°F) to consider an advantage.

    Returns:
        Dict with:
            cycles_ahead: Number of GFS cycles our forecast leads the market
                          (based on fetch freshness). 0 = no advantage.
            temp_shift_f: Absolute temperature shift between runs (0 if no prior).
            edge_bonus_cents: Suggested additional edge in cents (0-3).
    """
    now = reference_time or datetime.now(UTC)
    if forecast_fetched_at.tzinfo is None:
        forecast_fetched_at = forecast_fetched_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    our_run = latest_available_run(forecast_fetched_at)
    # Assume market embeds 1-cycle-old data (~6h delay for repricing)
    market_assumed_run = latest_available_run(now - timedelta(hours=6))

    # How many 6h cycles ahead are we?
    diff_hours = (our_run - market_assumed_run).total_seconds() / 3600.0
    cycles_ahead = max(0.0, diff_hours / 6.0)

    # Compute temperature shift between GFS runs
    temp_shift_f = 0.0
    if previous_forecast_high_f is not None:
        temp_shift_f = abs(current_forecast_high_f - previous_forecast_high_f)

    # Edge bonus: proportional to cycles + shift magnitude
    edge_bonus_cents = 0.0
    if cycles_ahead >= 1.0 and temp_shift_f >= min_temp_shift_f:
        # 1 cent per cycle, capped at 3
        edge_bonus_cents = min(3.0, cycles_ahead * 1.0)
        # Boost further if large shift
        if temp_shift_f >= 4.0:
            edge_bonus_cents = min(3.0, edge_bonus_cents + 1.0)

    return {
        "cycles_ahead": cycles_ahead,
        "temp_shift_f": temp_shift_f,
        "edge_bonus_cents": edge_bonus_cents,
    }
