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

_INSERT_SEED = """
    INSERT INTO strategy_trials (strategy, domain, reason)
    VALUES (%s, %s, %s)
    ON CONFLICT (strategy, domain) WHERE reason = 'seed' DO NOTHING
    RETURNING trial_id
"""

_COUNT = "SELECT COUNT(*) AS n FROM strategy_trials"


def register_seed_trial(db: Any, *, strategy: str, domain: str) -> bool:
    """Append one seed-trial row; True iff newly inserted (False = already seeded)."""
    row = db.execute_returning(_INSERT_SEED, (strategy, domain, SEED_REASON))
    return row is not None


def current_n_trials(db: Any) -> int:
    """The global monotonic trial count (append-only table -> COUNT(*) is monotonic)."""
    row = db.fetch_one_dict(_COUNT)
    return int(row["n"]) if row else 0
