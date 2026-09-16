"""Entry point for the dispatch_tasks worker (Pattern C, migration 019).

Wires :func:`sibyl.dispatch.worker.run_once` to a CLI + a systemd unit.
Opt-in via env var ``SIBYL_DISPATCH_WORKER=1`` (set in the unit's
``Environment=``) so a misconfigured drop doesn't trigger PR creation.

Mirrors :mod:`scripts.explain_consumer` — oneshot, env-gated,
max-tasks, dry-run, exit codes.

Exit codes
----------
  0  — at least one task processed to terminal status (completed/failed)
  3  — worker disabled (``SIBYL_DISPATCH_WORKER`` != 1 and no ``--force``)
  4  — the claim path's DB dependency is missing or unverifiable (the
       ``safe_timestamptz`` probe); NOT blessed by ``SuccessExitStatus``
  42 — queue was empty; nothing to do (the unit's ``SuccessExitStatus=42 3``;
       deliberately not 2, which is argparse's usage-error status and used to
       launder a bad flag into "idle, all fine")
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

# The claim path's DB dependency is missing (or unverifiable). Deliberately
# outside the unit's SuccessExitStatus — this is a real failure.
EXIT_SCHEMA = 4


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument(
        "--max-tasks",
        type=int,
        default=1,
        help="Max tasks to claim in this invocation (default 1).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Claim a task, log the brief, then fail(retry=True) instead of "
        "invoking claude. Proves the loop without burning tokens.",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Ignore SIBYL_DISPATCH_WORKER=1 gate (for manual testing).",
    )
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    logging.basicConfig(
        level=os.environ.get("SIBYL_LOG_LEVEL", "INFO"),
        format="[%(levelname)s] %(message)s",
    )
    if not args.force and os.environ.get("SIBYL_DISPATCH_WORKER", "0") != "1":
        print(
            "dispatch-worker disabled (set SIBYL_DISPATCH_WORKER=1 to enable)",
            file=sys.stderr,
        )
        return 3

    # Fail CLOSED on a pre-migration schema (panel round 2, O6): probe the
    # claim path's DB dependency BEFORE the first claim, so a stamped-but-
    # missing migration is one actionable line, not a 42883 traceback.
    from sibyl.dispatch.queue import claim_schema_error

    schema_error = claim_schema_error()
    if schema_error:
        logging.getLogger("dispatch_worker").error("dispatch-worker: %s", schema_error)
        return EXIT_SCHEMA

    from sibyl.dispatch.worker import run_once

    processed = 0
    for _ in range(max(1, args.max_tasks)):
        result = run_once(dry_run=args.dry_run)
        if result is None:
            break
        processed += 1
        print(
            f"dispatch_id={result.dispatch_id} status={result.status} "
            f"pr_url={result.pr_url or '-'} error={result.error or '-'}"
        )

    if processed == 0:
        # 42, not 2: this unit blesses its idle code, and 2 is the getopt
        # usage-error status, so argparse rejecting a bad flag was laundered
        # into "idle, all fine". 3 (disabled) keeps its meaning.
        return 42
    return 0


if __name__ == "__main__":
    sys.exit(main())
