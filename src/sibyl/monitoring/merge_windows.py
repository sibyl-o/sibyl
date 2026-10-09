"""The merge and CI quiet windows: when nothing merges to main and CI is not re-queued.

A merge to main is a deploy: gmk pulls main, and its post-merge hook restarts the
stale daemons shortly after. So the dashboard's merge and CI-rerun buttons refuse
inside the operator's quiet windows (PR-S, 2026-10-09):

* every day, ``[12:30, 17:00)`` UTC;
* every week, from Sunday 20:00 to Monday 04:30 America/New_York, on the WALL CLOCK
  (00:00–08:30Z under EDT, 01:00–09:30Z under EST).

Each window is half-open: it starts AT its first instant and ends just before its
last. The weekly window is computed in the zone itself, so it follows DST.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

#: The daily window, in UTC.
DAILY_START_UTC = time(12, 30)
DAILY_END_UTC = time(17, 0)
#: The weekly window, on the wall clock of :data:`WEEKLY_TZ`.
WEEKLY_TZ = "America/New_York"
WEEKLY_START_LOCAL = time(20, 0)  # Sunday
WEEKLY_END_LOCAL = time(4, 30)  # Monday
_SUNDAY, _MONDAY = 6, 0


@dataclass(frozen=True)
class QuietWindow:
    """One quiet window an instant falls in: its name and its bounds, in UTC."""

    name: str
    start: datetime
    end: datetime

    def describe(self) -> str:
        return f"{self.name} ({self.start:%Y-%m-%d %H:%M}Z to {self.end:%Y-%m-%d %H:%M}Z)"


def utcnow() -> datetime:
    """The clock the dashboard's gates read (a test pins it)."""
    return datetime.now(UTC)


def quiet_window_at(now: datetime) -> QuietWindow | None:
    """The quiet window ``now`` falls in, or None. ``now`` must be timezone-aware."""
    from zoneinfo import ZoneInfo

    from sibyl.civil import Basis, civil_day

    if now.tzinfo is None:
        raise ValueError("quiet_window_at needs a timezone-aware instant")
    utc = now.astimezone(UTC)
    # An internal policy window with no venue behind it, so its day is declared UTC.
    day = civil_day(utc, Basis.INTERNAL_UTC)
    day_start = datetime.combine(day, DAILY_START_UTC, tzinfo=UTC)
    day_end = datetime.combine(day, DAILY_END_UTC, tzinfo=UTC)
    if day_start <= utc < day_end:
        return QuietWindow("the daily 12:30-17:00Z quiet window", day_start, day_end)

    zone = ZoneInfo(WEEKLY_TZ)
    local = utc.astimezone(zone)
    if local.weekday() == _SUNDAY:
        sunday = local
    elif local.weekday() == _MONDAY:
        sunday = local - timedelta(days=1)
    else:
        return None
    # Wall-clock arithmetic in the zone, no day coerced to a date: ``replace`` and
    # ``+ timedelta`` on a zone-local instant move its wall clock, and ZoneInfo derives
    # each bound's offset from its own wall time, so a Sunday on either side of a DST
    # change keeps 20:00 and 04:30.
    start = sunday.replace(
        hour=WEEKLY_START_LOCAL.hour, minute=WEEKLY_START_LOCAL.minute, second=0, microsecond=0
    )
    end = (start + timedelta(days=1)).replace(
        hour=WEEKLY_END_LOCAL.hour, minute=WEEKLY_END_LOCAL.minute
    )
    if start <= local < end:
        return QuietWindow(
            "the weekly Sun 20:00 - Mon 04:30 America/New_York quiet window",
            start.astimezone(UTC),
            end.astimezone(UTC),
        )
    return None
