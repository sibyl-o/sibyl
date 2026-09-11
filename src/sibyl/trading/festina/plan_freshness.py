"""Refuse to execute a Festina plan from a previous cycle.

`sibyl festina execute` resolves its plan with `FestinaRunRepository.get_latest()`
— the most recent run, whatever its age. It reads `run_at` only to timestamp the
reconstructed `ConvictionScore` objects, never to decide whether the plan is too
old to act on.

The systemd unit does not close that gap either. `sibyl-festina-execute.service`
declares::

    After=network-online.target sibyl-festina-run.service
    Wants=network-online.target

`After=` ORDERS two units that are both starting; it does not PULL the other one
in. There is no `Wants=sibyl-festina-run.service`. So when `festina-run` fails
its freshness gate, errors, or simply does not fire on a Tuesday, the execute
timer still fires 45 minutes later and rebalances the paper book against LAST
WEEK's conviction scores — additively, and logging an ordinary-looking
``Placed: 7``. Nothing downstream records that the plan was seven days old.

Adding `Wants=` would be the wrong repair: it would make execute PULL the run,
and the run in turn pulls all five producers (they are `Type=oneshot` with
`RemainAfterExit=no`), regenerating the whole signal cascade mid-session at the
execute timer's own time. Refusing to trade a stale plan is the smaller claim.

WHAT THIS DOES NOT CATCH. It checks the AGE OF THE ROW, not the validity of the
plan. A run that inserted its row and then died with partial scores, or one
whose inputs were stale though the row is new, both look fresh here. The empty
case is caught separately by `_execute_async`'s existing "has empty scores"
check; the partial case is not caught anywhere and is tracked as follow-up.
Do not read a passing freshness check as "this plan is good".

FAIL-CLOSED. `run_at` is a native PG ``timestamp with time zone`` column and
psycopg returns an aware `datetime` (verified against the live gmk row:
``2026-09-01 14:13:06.806768+00:00``). It is still validated here rather than
assumed, because a schema or driver change that silently made it naive would
otherwise shift every age by the host's UTC offset — and a plan whose age cannot
be ESTABLISHED is refused exactly like one known to be old, on the same
principle as `weather/station_tz.local_day_has_closed` returning None instead of
guessing a timezone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

#: Maximum age of a run that `festina execute` will act on.
#:
#: Festina's cadence is WEEKLY. The incident this guard exists for is last
#: week's plan, which is ~168h old at execute time. The sequence it must NOT
#: refuse is a same-cycle retry: execute fails Tuesday on a transient broker
#: error, the operator investigates and re-runs Wednesday morning — ~25h. An
#: earlier draft defaulted to 24h and refused exactly that, measured against the
#: real gmk row (run 100, run_at 2026-09-01 14:13:06+00:00): at +25h it returned
#: "25.0h old", at 72h it admitted. A guard that blocks the ordinary recovery
#: path is the guard that gets disabled the first week it fires.
#:
#: 72h refuses the 168h incident with ~96h of margin and admits the retry.
DEFAULT_MAX_RUN_AGE_HOURS = 72

#: Clock skew tolerated before a run is called future-dated.
#:
#: `run_at` is written by Postgres and compared against the executing host's
#: clock. Those are the same box today, but a managed DB or a few seconds of NTP
#: drift would otherwise make a FRESH plan fail as "in the FUTURE" — refusing
#: good work for a rounding error. Beyond this, the timestamp is genuinely not
#: trustworthy and refusing is right.
FUTURE_SKEW_TOLERANCE = timedelta(minutes=5)


def _utcnow() -> datetime:
    """Current instant, as a seam.

    Tests patch THIS rather than passing `now` through every caller, so
    `_execute_async` does not need a clock parameter threaded down to it and the
    CLI fixtures can keep a pinned `run_at`. Without the seam the only way to
    make an execute fixture pass was to stamp it with the wall clock, which
    silently coupled 18 unrelated tests to the time of day they happened to run.
    """
    return datetime.now(UTC)


def stale_run_reason(
    run_at: object,
    *,
    now: datetime | None = None,
    max_age_hours: int = DEFAULT_MAX_RUN_AGE_HOURS,
) -> str | None:
    """Why this run must not be executed, or ``None`` if it may be.

    Returns a human-readable reason so the caller can print something an
    operator can act on, rather than a bare boolean that forces the log line to
    restate the policy.
    """
    if not isinstance(run_at, datetime):
        return (
            f"run_at is {type(run_at).__name__}, not a datetime — the plan's age "
            "cannot be established, so it is refused (fail-closed)"
        )
    if run_at.tzinfo is None or run_at.tzinfo.utcoffset(run_at) is None:
        return (
            "run_at is timezone-naive — its age is ambiguous by up to the host's "
            "UTC offset, and assuming a zone is how this class of defect begins"
        )

    reference = _utcnow() if now is None else now
    age = reference - run_at

    if age < -FUTURE_SKEW_TOLERANCE:
        return (
            f"run_at {run_at.isoformat()} is in the FUTURE relative to "
            f"{reference.isoformat()}, beyond {FUTURE_SKEW_TOLERANCE} of tolerated "
            "clock skew. A negative age trivially satisfies any maximum, so it is "
            "refused instead"
        )

    age_hours = max(age.total_seconds(), 0.0) / 3600.0
    if age_hours > max_age_hours:
        return (
            f"plan is {age_hours:.1f}h old (max {max_age_hours}h) — "
            f"run_at={run_at.isoformat()}. Festina runs weekly, so a plan this "
            "old is from a previous cycle; executing it would rebalance against "
            "stale conviction scores. Regenerate with:  systemctl start "
            "sibyl-festina-run.service && systemctl start "
            "sibyl-festina-execute.service"
        )
    return None
