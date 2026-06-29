#!/usr/bin/env python
"""One-shot ADR-021 scoreboard backfill — heal stale pre-#1133 binary series points.

A low-velocity binary series freezes at the wrong ``n``: e.g. a single settled mlb
contract that the paper daemon re-emitted 12× was scored BEFORE the #1133/#55
contract-id dedup existed, so its ``model_performance_series`` point carries
n_observations=12. ``ScoreboardSubscriber`` only recomputes on a NEW settlement, and
that series receives none, so the inflated point survives (the #1133 "corrects
existing PG data" step was never wired to a backfill). This re-scores every binary
``(model, version, domain)`` series from the CURRENT deduped ledger — idempotent
(``window_anchor`` upsert), observe-only. Run once on gmk to heal mlb_v1; safe to
re-run.

    /home/sibyl/sibyl/.venv/bin/python scripts/rescore_scoreboard.py
"""

from __future__ import annotations

import logging

from sibyl.monitoring.scoreboard import ScoreboardSubscriber

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def main() -> int:
    # Lazy get_db() inside the subscriber resolves the real PG connection.
    result = ScoreboardSubscriber().rescore_binary_series()
    print(f"rescore complete: {result['rescored']}/{result['keys']} binary series re-scored")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
