"""Shared monthly-budget pacer for The Odds API.

The Odds API bills credits = ``regions × markets`` per request and resets the
monthly allowance on the 1st at 00:00 UTC. The free tier is 500/month — small
enough that a naive caller exhausts it in the first few days of any in-season
period, after which every response silently degrades to ``[]`` (HTTP 401/429)
for the rest of the month.

Two consumers draw from ONE real allowance in SEPARATE processes:

  * the dashboard's :class:`~sibyl.monitoring.opportunities.odds_client.OddsClient`
    (sportsbook reference lines), and
  * the NFL :class:`~sibyl.domains.nfl.ingestion.odds_ingest.OddsIngester`
    (training-data odds history).

So the accounting must be shared. This tracker persists the last-known quota to
a small JSON file and enforces TWO limits before any billable call:

  1. **Reserve floor** — never spend below ``reserve`` remaining (headroom for
     manual / critical calls).
  2. **Pro-rated pace** — spread what's left evenly across the days remaining in
     the UTC month, so the allowance lasts the *whole* month instead of being
     burned up front. The pace re-derives from ``remaining`` each day, so
     under-spending early loosens later days and vice-versa.

The API's ``x-requests-remaining`` / ``x-requests-used`` response headers are the
source of truth; :meth:`record` syncs from them after every call. Between calls
and across process restarts the persisted value drives the pre-flight check.

**Fail-open by design.** A missing/corrupt state file or an absent header allows
the call — the goal is to stop *runaway* burn, not to wedge the feature. The
first real response corrects an optimistic cold-start estimate within one call;
:meth:`mark_exhausted` latches a hard stop when the API reports 401/429.
"""

from __future__ import annotations

import calendar
import json
import logging
import math
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_MONTHLY_LIMIT = 500  # The Odds API free tier
DEFAULT_RESERVE = 25
DEFAULT_PATH = Path("data") / "odds_api_budget.json"


def odds_request_cost(regions: str, markets: str) -> int:
    """Credits billed for one Odds API request = ``regions × markets``.

    The Odds API charges one credit per region per market on the featured-odds
    and per-event endpoints (the ``/historical`` endpoints cost 10× — multiply
    the result by 10 at the call site). Always at least 1.
    """
    n_regions = len([r for r in regions.split(",") if r.strip()]) or 1
    n_markets = len([m for m in markets.split(",") if m.strip()]) or 1
    return max(1, n_regions * n_markets)


@dataclass
class OddsBudgetState:
    """Persisted quota snapshot. ``period``/``day`` are UTC ``YYYY-MM``/``YYYY-MM-DD``."""

    period: str
    remaining: int
    used: int
    day: str
    spent_today: int
    updated_at: str


@dataclass
class OddsBudget:
    """Cross-process pacer for the Odds API monthly allowance.

    All public methods accept ``now=`` for deterministic testing; it defaults to
    ``datetime.now(UTC)``.
    """

    monthly_limit: int = DEFAULT_MONTHLY_LIMIT
    reserve: int = DEFAULT_RESERVE
    persist_path: Path | None = field(default=DEFAULT_PATH)

    @classmethod
    def from_env(cls) -> OddsBudget:
        """Build from ``ODDS_API_MONTHLY_LIMIT`` / ``ODDS_API_RESERVE`` (with defaults)."""
        return cls(
            monthly_limit=_int_env("ODDS_API_MONTHLY_LIMIT", DEFAULT_MONTHLY_LIMIT),
            reserve=_int_env("ODDS_API_RESERVE", DEFAULT_RESERVE),
        )

    # ── time helpers ─────────────────────────────────────────────────────
    @staticmethod
    def _now(now: datetime | None) -> datetime:
        return now or datetime.now(UTC)

    @staticmethod
    def _period(now: datetime) -> str:
        return now.strftime("%Y-%m")

    @staticmethod
    def _day(now: datetime) -> str:
        return now.strftime("%Y-%m-%d")

    @staticmethod
    def _days_left_in_month(now: datetime) -> int:
        last = calendar.monthrange(now.year, now.month)[1]
        return max(1, last - now.day + 1)  # inclusive of today

    # ── state I/O ────────────────────────────────────────────────────────
    def _fresh(self, now: datetime) -> OddsBudgetState:
        return OddsBudgetState(
            period=self._period(now),
            remaining=self.monthly_limit,
            used=0,
            day=self._day(now),
            spent_today=0,
            updated_at=now.isoformat(),
        )

    def _load(self) -> OddsBudgetState | None:
        if self.persist_path is None or not self.persist_path.is_file():
            return None
        try:
            raw = json.loads(self.persist_path.read_text(encoding="utf-8"))
            return OddsBudgetState(
                period=str(raw["period"]),
                remaining=int(raw["remaining"]),
                used=int(raw["used"]),
                day=str(raw.get("day", "")),
                spent_today=int(raw.get("spent_today", 0)),
                updated_at=str(raw.get("updated_at", "")),
            )
        except (OSError, KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
            logger.info("odds budget state unreadable (%s) — treating as cold", exc)
            return None

    def _save(self, st: OddsBudgetState) -> None:
        if self.persist_path is None:
            return
        try:
            self.persist_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.persist_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "period": st.period,
                        "remaining": st.remaining,
                        "used": st.used,
                        "day": st.day,
                        "spent_today": st.spent_today,
                        "updated_at": st.updated_at,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.persist_path)
        except OSError as exc:
            logger.warning("odds budget persist failed: %s", exc)

    def _synced(self, now: datetime) -> OddsBudgetState:
        """Load + roll over period/day. Pure in-memory (not persisted here)."""
        st = self._load()
        if st is None:
            return self._fresh(now)
        cur_period, cur_day = self._period(now), self._day(now)
        if st.period != cur_period:
            # New UTC month → the API has reset the allowance. We don't know the
            # exact remaining until the next call, so assume the full limit.
            return self._fresh(now)
        if st.day != cur_day:
            st.day = cur_day
            st.spent_today = 0
        return st

    # ── public API ───────────────────────────────────────────────────────
    def remaining(self, *, now: datetime | None = None) -> int:
        return self._synced(self._now(now)).remaining

    def can_spend(self, cost: int, *, now: datetime | None = None) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` for a request costing ``cost`` credits."""
        now = self._now(now)
        st = self._synced(now)

        if st.remaining - cost < self.reserve:
            return False, (
                f"reserve floor: {st.remaining} remaining, cost {cost}, reserve {self.reserve}"
            )

        days_left = self._days_left_in_month(now)
        daily_budget = max(1, math.ceil((st.remaining - self.reserve) / days_left))
        if st.spent_today + cost > daily_budget:
            return False, (
                f"daily pace: spent {st.spent_today}+{cost} > "
                f"{daily_budget}/day ({days_left}d left, {st.remaining} remaining)"
            )
        return True, "ok"

    def record(
        self,
        *,
        remaining: int | None = None,
        used: int | None = None,
        cost_spent: int = 0,
        now: datetime | None = None,
    ) -> None:
        """Persist the outcome of a call.

        ``remaining``/``used`` come from the response headers (authoritative when
        present); ``cost_spent`` advances the per-day pace counter. Read-modify-
        write against the shared file so a concurrent process's spend isn't lost.
        """
        now = self._now(now)
        st = self._synced(now)
        if remaining is not None:
            st.remaining = max(0, int(remaining))
        elif cost_spent:
            # No header to trust — decrement our local estimate so the pace and
            # floor still tighten.
            st.remaining = max(0, st.remaining - cost_spent)
        if used is not None:
            st.used = int(used)
        st.spent_today += max(0, cost_spent)
        st.updated_at = now.isoformat()
        self._save(st)

    def mark_exhausted(self, *, now: datetime | None = None) -> None:
        """Latch a hard stop after the API reports out-of-credits (401/429)."""
        now = self._now(now)
        st = self._synced(now)
        st.remaining = 0
        st.updated_at = now.isoformat()
        self._save(st)

    def status_line(self, *, now: datetime | None = None) -> str:
        now = self._now(now)
        st = self._synced(now)
        days_left = self._days_left_in_month(now)
        pace = max(1, math.ceil((st.remaining - self.reserve) / days_left))
        return (
            f"odds-budget: {st.remaining}/{self.monthly_limit} remaining, "
            f"{st.spent_today} spent today, pace {pace}/day, {days_left}d left"
        )


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("%s=%r is not an int — using %d", name, raw, default)
        return default
