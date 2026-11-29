"""One seasonality gate for the sports domains: no retrain or registration while the
domain has no settling events (operator decision 2026-11-28).

A sports domain (:data:`SEASONAL_DOMAINS`: mlb, nhl, nfl) may train and register a model
only while its own games table shows a game SETTLED in the last
:data:`SETTLED_LOOKBACK_DAYS` days or one SCHEDULED in the next
:data:`SCHEDULE_LOOKAHEAD_DAYS`. Both zero refuses. So does a table that cannot be read
(no database, a missing table, a failed query): FAIL CLOSED. An empty table is "both
zero", so an unloaded schedule refuses too.

That is the opposite of ``scripts/capture_nfl_prop_ladders.py::_in_season``, which reads
an empty or unreadable schedule as IN season, because there an empty read must stay a
detection. Here the cheap direction is not training: an off-season model is a registry
row the autopilot evaluates and a canary may promote, fitted to a validation season
nothing is settling against.

The doors, as for the weather retrain freeze (``retrain_freeze``, whose docstring is why
a gate inside ``run_once`` alone would be silently partial):

* ``cli.training._train_mlb``, ``cli.training._train_nhl`` and the nfl path of
  ``cli.training.train_impl``: the TRAINING BOUNDARY that ``sibyl train <d>`` reaches,
  and through it every scheduled door (``retrain_sports_weekly.sh``, ``sibyl-train``,
  the supervisor's refit, the autopilot's trainer subprocess). Refused before the
  trainer runs (``train_impl``'s best-effort max-season lookup reads first).
* ``cli.training._train_bayesian``: ``sibyl train bayesian`` and ``--bayesian`` for a
  sports domain, refused before the R/Stan subprocess.
* ``cli.training._auto_register_model``: the REGISTRATION boundary, for any other caller.
* ``retrain_loop.run_once`` records the decision (``out_of_season``) in the audit trail the
  way a freeze is recorded, and trains nothing.

EXIT CODES at the CLI doors. Out of season is an expected answer for half the year, not a
fault: those doors exit :data:`EXIT_OUT_OF_SEASON` (75, EX_TEMPFAIL), which every
scheduled unit that reaches the gate declares as success (``SuccessExitStatus=0 75``:
``sibyl-train``, ``sibyl-retrain-nfl``), so an off-season week is a clean skip, not a
failed unit. A schedule that cannot be read exits 1: that is a fault, and it should page.

"Settled" is a game with both scores recorded. "Scheduled" is a game in the look-ahead
window without both (an MLB game marked Cancelled or Postponed is not scheduled). The
windows are UTC days: an internal schedule, with no venue rule behind it. The gate reads
what the table holds, not what the venue settles (ADR-031): ``mlb_games`` holds no
postseason rows (its last game on gmk is 2026-09-27), so the gate calls MLB out of season
through an October postseason the venue is settling.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.civil import Basis, civil_day

SEASONAL_DOMAINS: tuple[str, ...] = ("mlb", "nhl", "nfl")
SETTLED_LOOKBACK_DAYS = 14
SCHEDULE_LOOKAHEAD_DAYS = 7

#: The decision recorded when the gate refuses (``RetrainOutcome.decision``).
OUT_OF_SEASON = "out_of_season"
#: A CLI door's exit status for an out-of-season refusal (EX_TEMPFAIL: try again later).
#: Not 1 (a fault), 3 (equities_revalidate's) or 42 (a paged finding).
EXIT_OUT_OF_SEASON = 75

_SETTLED = "home_score IS NOT NULL AND away_score IS NOT NULL"
_UNSETTLED = "(home_score IS NULL OR away_score IS NULL)"

#: Per domain: (table, the column a window is read on, extra "scheduled" condition).
_TABLES: dict[str, tuple[str, str, str]] = {
    "mlb": (
        "mlb_games",
        "game_date",
        " AND coalesce(status, '') NOT IN ('Cancelled', 'Postponed')",
    ),
    "nhl": ("nhl_games", "game_date", ""),
    "nfl": ("games", "kickoff", ""),
}


def _sql(domain: str) -> str:
    table, col, scheduled_extra = _TABLES[domain]
    return (
        f"SELECT count(*) FILTER (WHERE {_SETTLED} AND {col} >= %s AND {col} <= %s) AS settled, "
        f"count(*) FILTER (WHERE {_UNSETTLED} AND {col} >= %s AND {col} <= %s"
        f"{scheduled_extra}) AS scheduled "
        f"FROM {table} WHERE {col} >= %s AND {col} <= %s"
    )


class OutOfSeason(RuntimeError):
    """A train or a registration the seasonality gate refuses."""

    def __init__(self, decision: SeasonDecision) -> None:
        super().__init__(decision.message)
        self.decision = decision


@dataclass(frozen=True)
class SeasonDecision:
    domain: str
    #: Settled games in the look-back window; ``None`` when the table could not be read.
    settled: int | None
    #: Unsettled games in the look-ahead window; ``None`` when the table could not be read.
    scheduled: int | None
    since: str
    until: str
    error: str | None = None

    @property
    def refused(self) -> bool:
        return self.error is not None or not (self.settled or self.scheduled)

    @property
    def decision(self) -> str:
        return OUT_OF_SEASON if self.refused else "in_season"

    @property
    def message(self) -> str:
        table = _TABLES[self.domain][0]
        if self.error is not None:
            return (
                f"{self.domain}: the season cannot be read from {table} ({self.error}); "
                "refusing to train or register (fail closed)"
            )
        window = (
            f"{self.settled} settled game(s) {self.since}..now and {self.scheduled} "
            f"scheduled now..{self.until} in {table}"
        )
        if self.refused:
            return f"{self.domain} is out of season: {window}; refusing to train or register"
        return f"{self.domain} is in season: {window}"


def season_decision(
    domain: str, now: datetime | None = None, *, db: Any = None
) -> SeasonDecision | None:
    """The gate's verdict for ``domain`` at ``now``; ``None`` for a domain with no season
    (crypto, equities, economics, weather). Never raises for a seasonal domain: a failure
    to read is a decision (``error`` set, refused)."""
    if domain not in SEASONAL_DOMAINS:
        return None
    now = now or datetime.now(UTC)
    if domain == "nfl":
        since: Any = now - timedelta(days=SETTLED_LOOKBACK_DAYS)
        until: Any = now + timedelta(days=SCHEDULE_LOOKAHEAD_DAYS)
        mid: Any = now
    else:
        mid = civil_day(now, Basis.INTERNAL_UTC)
        since = mid - timedelta(days=SETTLED_LOOKBACK_DAYS)
        until = mid + timedelta(days=SCHEDULE_LOOKAHEAD_DAYS)
    shown = (since.isoformat(), until.isoformat())
    try:
        if db is None:
            from sibyl.db import get_db

            db = get_db()
        row = db.fetch_one_dict(_sql(domain), (since, mid, mid, until, since, until))
        if not row:
            raise LookupError("the count query returned no row")
        settled, scheduled = int(row["settled"] or 0), int(row["scheduled"] or 0)
    except Exception as exc:  # noqa: BLE001 — fail closed: any failure to read refuses
        return SeasonDecision(
            domain, None, None, *shown, error=f"{type(exc).__name__}: {exc}"[:300]
        )
    return SeasonDecision(domain, settled, scheduled, *shown)


def guard_in_season(
    domain: str, now: datetime | None = None, *, db: Any = None
) -> SeasonDecision | None:
    """Raise :class:`OutOfSeason` when the gate refuses ``domain``; otherwise return its
    decision (``None`` for a domain with no season)."""
    decision = season_decision(domain, now, db=db)
    if decision is not None and decision.refused:
        raise OutOfSeason(decision)
    return decision
