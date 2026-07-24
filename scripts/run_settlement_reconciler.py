#!/usr/bin/env python
"""Run the aged-open settlement reconciler (M5, ADR-026) — oneshot entrypoint.

Back-fills alpha_event_ledger rows the live settle sweep missed: cache replay →
one bounded Kalshi bulk-API attempt → quarantine-with-reason for contracts the
API definitively no longer knows. Observe-only for trading (measurement ledger
writes only). See ``sibyl/learning/settlement_reconciler.py`` for the policy.

Usage:
    uv run python scripts/run_settlement_reconciler.py                # dry-run (default)
    uv run python scripts/run_settlement_reconciler.py --execute      # apply
    uv run python scripts/run_settlement_reconciler.py --domain crypto --no-api

Prints the JSON summary as the LAST line (machine-parseable). Exit 0 on a
completed pass (including one with quarantines), 1 on a hard failure.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--domain", default="crypto", help="ledger domain to reconcile")
    ap.add_argument(
        "--execute",
        action="store_true",
        help="apply writes (default is dry-run: report the disposition only)",
    )
    ap.add_argument(
        "--no-api",
        action="store_true",
        help="skip the Kalshi bulk-API tier (cache-only; nothing is quarantined)",
    )
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from sibyl.learning.settlement_reconciler import run_reconcile_sync

    try:
        summary = run_reconcile_sync(
            domain=args.domain,
            dry_run=not args.execute,
            use_api=not args.no_api,
        )
    except Exception:
        logging.getLogger(__name__).exception("settlement reconciler failed")
        return 1

    print(json.dumps(summary.as_dict(), default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
