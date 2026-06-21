"""Sport-season calendar: offseason/preseason/regular/playoffs detection.

Used by sport scanners (NHL/MLB/NFL) to set their :class:`DomainStatus`.
Weather and economics ignore this entirely — they're always-active.

The detection is defensive: combines (a) calendar windows, (b) recent
DB game activity, and (c) Kalshi market presence. None on its own is
reliable (calendars vary year-to-year, DB ingest can lag, Kalshi lists
offseason futures), so the combination cushions against any one signal
being stale or wrong.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .base import OpportunityStatus, SeasonStatus

_ET = ZoneInfo("America/New_York")


def _et_today() -> date:
    """Return today's date in US/Eastern time.

    Scanners use this for season/calendar logic so that a 8pm ET scan
    (= next UTC day after 8pm ET → midnight UTC) doesn't trigger an
    off-by-one at month or day-of-month boundaries (e.g. April 14 ET
    is still regular season; April 15 ET flips to playoffs).
    """
    return datetime.now(_ET).date()


@dataclass(frozen=True)
class _SeasonWindow:
    preseason_months: tuple[int, ...]
    regular_months: tuple[int, ...]
    playoff_months: tuple[int, ...]
    offseason_months: tuple[int, ...]


_WINDOWS: dict[str, _SeasonWindow] = {
    "nhl": _SeasonWindow(
        preseason_months=(9,),
        regular_months=(10, 11, 12, 1, 2, 3, 4),
        playoff_months=(4, 5, 6),
        offseason_months=(7, 8),
    ),
    "mlb": _SeasonWindow(
        preseason_months=(2, 3),
        regular_months=(3, 4, 5, 6, 7, 8, 9, 10),
        playoff_months=(10, 11),
        offseason_months=(11, 12, 1),
    ),
    "nfl": _SeasonWindow(
        preseason_months=(8,),
        regular_months=(9, 10, 11, 12, 1),
        playoff_months=(1, 2),
        offseason_months=(3, 4, 5, 6, 7),
    ),
}


def _calendar_status(domain: str, today: date) -> SeasonStatus:
    win = _WINDOWS.get(domain)
    if win is None:
        return SeasonStatus.UNKNOWN
    m = today.month
    # Resolve month-overlap edge cases by day-of-month.
    if domain == "nhl" and m == 4:
        return SeasonStatus.REGULAR_SEASON if today.day < 15 else SeasonStatus.PLAYOFFS
    if domain == "nfl" and m == 1:
        return SeasonStatus.REGULAR_SEASON if today.day <= 7 else SeasonStatus.PLAYOFFS
    if m in win.playoff_months:
        return SeasonStatus.PLAYOFFS
    if m in win.regular_months:
        return SeasonStatus.REGULAR_SEASON
    if m in win.preseason_months:
        return SeasonStatus.PRESEASON
    if m in win.offseason_months:
        return SeasonStatus.OFFSEASON
    return SeasonStatus.UNKNOWN


def detect_season_status(
    domain: str,
    today: date,
    *,
    last_completed_game: date | None = None,
    next_scheduled_game: date | None = None,
    last_game_type: str | None = None,
) -> SeasonStatus:
    """Combine calendar window + DB game activity to detect status.

    Priority:
        1. Terminal-season guard: championship final completed, no games
           scheduled, within playoff-tail window → OFFSEASON.
        2. Scheduled game within 14 days → active (resolve playoff/regular by calendar).
        3. Recent completed game (<7 days) → active.
        4. Calendar fallback.

    Kalshi presence is intentionally NOT used here — Kalshi lists
    Cup/World Series futures year-round, so it's not a reliable
    "is the season actually happening" signal.

    ``last_game_type`` carries the game_type column from the most-recent
    completed DB row (e.g. ``'P'`` for playoff, ``'R'`` for regular season).
    Currently only threaded through by the NHL scanner.  MLB and NFL callers
    leave it at the default ``None``; the guard simply won't fire for them
    until their callers are updated.
    """
    win = _WINDOWS.get(domain)
    if win is None:
        return SeasonStatus.UNKNOWN

    cal = _calendar_status(domain, today)

    # ── Terminal-season guard ─────────────────────────────────────────────
    # Fire when ALL of:
    #   (a) no next scheduled game (season is over from the DB's perspective)
    #   (b) most-recent completed game was a playoff game  (game_type == 'P')
    #   (c) today is in / just past the league's playoff-tail month
    #       (NHL=June, MLB=November, NFL=February) — guards against an empty
    #       DB in October forcing OFFSEASON at the start of a new season
    #   (d) last completed game is recent-but-not-ancient (≤ 45 days)
    #
    # The tail-month check is the critical false-OFFSEASON guard: a stale DB
    # in October won't fire this (October is not in NHL's playoff tail).
    _PLAYOFF_TAIL_MONTHS: dict[str, int] = {"nhl": 6, "mlb": 11, "nfl": 2}
    tail_month = _PLAYOFF_TAIL_MONTHS.get(domain)
    if (
        tail_month is not None
        and next_scheduled_game is None
        and last_game_type is not None
        and last_game_type.upper() == "P"
        and last_completed_game is not None
        and 0 <= (today - last_completed_game).days <= 45
        and today.month in (tail_month, tail_month + 1 if tail_month < 12 else 1)
    ):
        return SeasonStatus.OFFSEASON

    if next_scheduled_game is not None:
        gap = (next_scheduled_game - today).days
        if 0 <= gap <= 14:
            return (
                cal
                if cal in (SeasonStatus.PLAYOFFS, SeasonStatus.REGULAR_SEASON)
                else SeasonStatus.REGULAR_SEASON
            )

    if last_completed_game is not None:
        ago = (today - last_completed_game).days
        if 0 <= ago <= 7:
            return (
                cal
                if cal in (SeasonStatus.PLAYOFFS, SeasonStatus.REGULAR_SEASON)
                else SeasonStatus.REGULAR_SEASON
            )

    return cal


def season_to_opportunity_status(s: SeasonStatus) -> OpportunityStatus:
    """Map sports-only :class:`SeasonStatus` to the universal enum."""
    return {
        SeasonStatus.OFFSEASON: OpportunityStatus.OFFSEASON,
        SeasonStatus.PRESEASON: OpportunityStatus.PRESEASON,
        SeasonStatus.REGULAR_SEASON: OpportunityStatus.REGULAR_SEASON,
        SeasonStatus.PLAYOFFS: OpportunityStatus.PLAYOFFS,
        SeasonStatus.UNKNOWN: OpportunityStatus.UNKNOWN,
    }[s]


def season_label(domain: str, status: SeasonStatus) -> str:
    """Short human label for the dashboard status badge."""
    base = {
        SeasonStatus.OFFSEASON: "Offseason",
        SeasonStatus.PRESEASON: "Preseason",
        SeasonStatus.REGULAR_SEASON: "Regular season",
        SeasonStatus.PLAYOFFS: "Playoffs",
        SeasonStatus.UNKNOWN: "Unknown",
    }[status]
    return f"{domain.upper()} · {base}"


def next_milestone(domain: str, today: date) -> str | None:
    """Approximate human label for the *next* season transition.

    Used by offseason empty-state cards. These are deliberately loose —
    real season schedules vary year-to-year. The intent is "give the
    operator a feel for how long until things matter again", not exact
    dates.
    """
    win = _WINDOWS.get(domain)
    if win is None:
        return None

    if domain == "nhl":
        # Offseason July-Aug; preseason Sept; regular starts early Oct.
        if today.month in (7, 8):
            target = date(today.year, 10, 1)
            days = (target - today).days
            return f"Regular season · ~Oct 1 ({days}d)"
        if today.month == 9:
            target = date(today.year, 10, 1)
            days = (target - today).days
            return f"Regular season · ~Oct 1 ({days}d)"
    elif domain == "mlb":
        if today.month in (11, 12, 1):
            yr = today.year if today.month == 1 else today.year + 1
            target = date(yr, 3, 27)
            days = (target - today).days
            return f"Regular season · ~Mar 27 ({days}d)"
        if today.month == 2:
            target = date(today.year, 3, 27)
            days = (target - today).days
            return f"Regular season · ~Mar 27 ({days}d)"
    elif domain == "nfl":
        if today.month in range(2, 9):
            # NFL preseason mid-Aug, regular starts ~Sept 4-7.
            target_year = today.year
            target = date(target_year, 9, 4)
            if target < today:
                target = date(target_year + 1, 9, 4)
            days = (target - today).days
            return f"Regular season · ~Sept 4 ({days}d)"
    return None
