"""Festina staleness probe for the supervisor (ADR-002 discipline pattern #1).

Weekly cadence — ADR-002 pattern #1 — relies on `sibyl-festina-run.timer`
firing every Tuesday. The systemd timer's `Persistent=true` catches one
missed Tuesday (boots up and fires the overdue run), but two missed
Tuesdays in a row means the discipline has silently broken down. This
module is a probe the supervisor's Watcher can poll on every cycle to
detect that state.

Deliberately a probe, not an alert:
    - Returns (is_stale, message). No side effects.
    - Caller decides how to surface (AlertManager, Slack, dashboard).
    - Keeps the supervisor's alert policy in one place, not scattered
      per-probe.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.db import SibylDatabase, get_db

logger = logging.getLogger(__name__)

# 10 days chosen as the staleness threshold: a single missed Tuesday
# still catches up via systemd's Persistent=true on next boot, so a
# single-week gap is not cause for alarm. 10 days means at least two
# Tuesdays have passed without a run, which is when the cadence is
# genuinely broken.
DEFAULT_STALENESS_THRESHOLD = timedelta(days=10)


@dataclass(frozen=True)
class FestinaStalenessReport:
    """Result of one staleness probe.

    Callers that only gate on `is_stale` will miss sustained-probe-failure
    cases where we cannot tell whether the data is fresh or stale. The
    `probe_error` field lets a Watcher distinguish "known-fresh" from
    "unknown due to DB outage" and alert on the latter separately.
    """

    is_stale: bool
    latest_run_at: datetime | None  # None if festina_runs is empty or probe failed
    age: timedelta | None  # None if latest_run_at is None
    threshold: timedelta
    message: str  # human-readable summary
    probe_error: bool = False  # True iff the probe could not execute


class FestinaStalenessCheck:
    """Queries festina_runs.run_at and reports staleness vs threshold."""

    def __init__(
        self,
        db: SibylDatabase | None = None,
        threshold: timedelta = DEFAULT_STALENESS_THRESHOLD,
    ) -> None:
        self._db = db
        self._threshold = threshold

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def check(self, now: datetime | None = None) -> FestinaStalenessReport:
        """Run the probe. `now` is injectable for deterministic tests."""
        now = now or datetime.now(UTC)
        try:
            with self.db.get_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT run_at FROM festina_runs ORDER BY run_at DESC LIMIT 1")
                    row = cur.fetchone()
        except Exception as exc:  # noqa: BLE001 — probe must not poison callers
            logger.warning("FestinaStalenessCheck DB query failed: %s", exc)
            return FestinaStalenessReport(
                is_stale=False,
                latest_run_at=None,
                age=None,
                threshold=self._threshold,
                message=f"probe failed: {exc}",
                probe_error=True,
            )

        if row is None:
            # No runs ever — treat as stale so the operator is notified on
            # first deployment that the weekly timer hasn't fired yet.
            return FestinaStalenessReport(
                is_stale=True,
                latest_run_at=None,
                age=None,
                threshold=self._threshold,
                message="no festina_runs rows — weekly pipeline has never run",
            )

        latest = row[0]
        # DB may return naive if the column is TIMESTAMP WITHOUT TZ; defend.
        if latest.tzinfo is None:
            latest = latest.replace(tzinfo=UTC)
        age = now - latest
        is_stale = age > self._threshold
        if is_stale:
            message = (
                f"latest Festina run was {age.days}d {age.seconds // 3600}h ago "
                f"(threshold {self._threshold.days}d); weekly cadence broken"
            )
        else:
            message = f"Festina run {age.days}d {age.seconds // 3600}h ago (fresh)"
        return FestinaStalenessReport(
            is_stale=is_stale,
            latest_run_at=latest,
            age=age,
            threshold=self._threshold,
            message=message,
        )
