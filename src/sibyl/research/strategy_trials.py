"""Global monotonic n_trials counter (PG ``strategy_trials``, migration 051).

Phase 4 writes seed rows (one per seeded strategy, idempotent per
``(strategy, domain)`` — a same-named strategy in a DIFFERENT domain is a
distinct trial, not a silent no-op that would under-count n_trials); Phase 5's
DSR consumes :func:`current_n_trials` as the multiple-testing deflator.
FAIL-LOUD by design: the only writer is offline operator tooling (the seeder),
where a swallowed DB error would silently un-deflate every future DSR — raise
instead.
"""

from __future__ import annotations

from typing import Any

SEED_REASON = "seed"

#: Prefix marking a row as a non-trial. A quarantined row STAYS in the table —
#: the append-only invariant this module documents is load-bearing, since
#: COUNT(*) is monotonic precisely because nothing is ever deleted — but it is
#: excluded from the counts that deflate a DSR, because it never represented a
#: real trial.
#:
#: Introduced 2026-07-31 for 23 rows a unit test wrote into production
#: (`alpha`, `beta`, `strat_00..13`, `aaa`/`bbb`/`ccc`, `flaky`, `heavy`,
#: `listed_strat`, `unlisted_strat` — every one a literal in
#: tests/unit/scripts/test_run_r_strategies.py). They inflated the rstrat floor
#: from 40 real strategies to 63. Quarantine rather than DELETE keeps the audit
#: trail INSIDE the database and preserves the monotonicity invariant a delete
#: would have silently broken.
#: See docs/preregistration/2026-08-19-decision-protocol-amendment-01.md.
QUARANTINE_PREFIX = "quarantine:"

_INSERT_SEED = """
    INSERT INTO strategy_trials (strategy, domain, reason)
    VALUES (%s, %s, %s)
    ON CONFLICT (strategy, domain) WHERE reason = 'seed' DO NOTHING
    RETURNING trial_id
"""

# `starts_with(...)` rather than `LIKE 'quarantine:%'`: a literal `%` must be
# escaped as `%%` in a statement psycopg2 also interpolates parameters into,
# and the two counts below differ in whether they take parameters — so one
# would need the escape and the other must not have it. That asymmetry is a
# latent bug for whoever edits these next; `starts_with` sidesteps it entirely.
_NOT_QUARANTINED = "NOT starts_with(reason, 'quarantine:')"

_COUNT = f"SELECT COUNT(*) AS n FROM strategy_trials WHERE {_NOT_QUARANTINED}"
_COUNT_DOMAIN = f"SELECT COUNT(*) FROM strategy_trials WHERE domain = %s AND {_NOT_QUARANTINED}"


def register_seed_trial(db: Any, *, strategy: str, domain: str) -> bool:
    """Append one seed-trial row; True iff newly inserted (False = already seeded)."""
    row = db.execute_returning(_INSERT_SEED, (strategy, domain, SEED_REASON))
    return row is not None


def current_n_trials(db: Any) -> int:
    """The global trial count, excluding quarantined non-trials.

    Still monotonic in the sense that matters — the table is append-only, and
    quarantining is a one-way operator action recorded in ``reason``, never a
    delete. Counting quarantined rows would deflate every DSR by trials that
    never happened.
    """
    row = db.fetch_one_dict(_COUNT)
    return int(row["n"]) if row else 0


def domain_n_trials(db: Any, domain: str) -> int:
    """Ever-tried trial count for ONE domain (the per-domain DSR floor —
    the global current_n_trials() spans all domains and would over-deflate).

    Uses ``execute_returning`` (a fetchone()-shaped single row, e.g. ``(9,)``
    for a COUNT(*) — mirrors the convention ``register_seed_trial`` uses
    above), not ``fetch_one_dict`` as ``current_n_trials`` does.
    """
    row = db.execute_returning(_COUNT_DOMAIN, (domain,))
    return int(row[0]) if row else 0
