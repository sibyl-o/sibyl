#!/usr/bin/env python3
"""Quarantine test-fabricated rows in PG ``strategy_trials`` (2026-07-31).

Why this is a script and not a hand-typed UPDATE
------------------------------------------------
The rows it touches are an input to a PRE-REGISTERED decision (the 2026-08-19
look, protocol frozen 2026-07-09). A one-off ``psql`` command leaves no
reproducible artifact, and "trust me, I ran the right UPDATE" is exactly the
kind of claim a pre-registration exists to make unnecessary. This script names
the exact rows, refuses anything it cannot justify, and prints a before/after
count that the amendment quotes.

What happened
-------------
``tests/unit/scripts/test_run_r_strategies.py`` resolved the ambient PG pool
and wrote 23 seed rows into production. Every name below is a literal in that
file; none is a real roster sleeve. They inflated the ``rstrat`` DSR
multiple-testing floor from 40 real strategies to 63.

Quarantine, not DELETE: ``strategy_trials`` is append-only, and its monotonic
COUNT(*) guarantee holds *because* nothing is ever deleted. Flipping ``reason``
to ``quarantine:...`` keeps the audit trail inside the database, preserves the
invariant, and is reversible with a single UPDATE.

Usage::

    python scripts/quarantine_test_strategy_trials.py --dry-run   # default
    python scripts/quarantine_test_strategy_trials.py --apply

See ``docs/preregistration/2026-08-19-decision-protocol-amendment-01.md``.
"""

from __future__ import annotations

import argparse
import sys

from sibyl.db import get_db
from sibyl.research.strategy_trials import QUARANTINE_PREFIX, current_n_trials, domain_n_trials

#: The exact fabricated strategy names, each a literal in
#: tests/unit/scripts/test_run_r_strategies.py. Enumerated rather than
#: pattern-matched: a regex like ``^strat_\d+$`` would be one careless edit
#: away from quarantining a real sleeve, and the whole point is that this
#: action is auditable and cannot over-reach.
FABRICATED = (
    "aaa",
    "alpha",
    "bbb",
    "beta",
    "ccc",
    "flaky",
    "heavy",
    "listed_strat",
    "unlisted_strat",
    *[f"strat_{i:02d}" for i in range(14)],
)

REASON = f"{QUARANTINE_PREFIX}test_fabrication_20260731"

_SELECT = """
    SELECT trial_id, strategy, domain, reason, registered_at
    FROM strategy_trials
    WHERE strategy = ANY(%s)
    ORDER BY strategy
"""

_UPDATE = """
    UPDATE strategy_trials
    SET reason = %s
    WHERE strategy = ANY(%s) AND NOT starts_with(reason, %s)
    RETURNING trial_id
"""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="perform the update (default: dry-run)")
    args = ap.parse_args()

    db = get_db()

    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_SELECT, (list(FABRICATED),))
        rows = cur.fetchall()

    print(f"matched {len(rows)} row(s) of {len(FABRICATED)} known-fabricated names")
    for r in rows:
        print(f"  trial_id={r[0]:<6} {r[1]:<16} domain={r[2]:<10} reason={r[3]!r}")

    if len(rows) != 23:
        # Loud, not fatal-by-assert: a differing count means the world moved
        # (rows already quarantined, or — the case that matters — a REAL
        # strategy now shares one of these names). Either way a human decides.
        print(
            f"\n!! expected 23 rows, found {len(rows)}. Investigate before applying: "
            "a real roster sleeve must never be quarantined.",
            file=sys.stderr,
        )
        if args.apply:
            return 2

    before_global = current_n_trials(db)
    before_rstrat = domain_n_trials(db, "rstrat")
    print(f"\nbefore: n_trials(global)={before_global}  n_trials(rstrat)={before_rstrat}")

    if not args.apply:
        print("\nDRY RUN — nothing written. Re-run with --apply.")
        return 0

    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_UPDATE, (REASON, list(FABRICATED), QUARANTINE_PREFIX))
        updated = cur.fetchall()

    after_global = current_n_trials(db)
    after_rstrat = domain_n_trials(db, "rstrat")
    print(f"quarantined {len(updated)} row(s) with reason={REASON!r}")
    print(f"after:  n_trials(global)={after_global}  n_trials(rstrat)={after_rstrat}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
