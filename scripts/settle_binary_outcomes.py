#!/usr/bin/env python3
"""Per-domain settlement poller: settlements.jsonl → validator_outcomes.jsonl.

Drains a binary domain's in-process settlements (already realized + logged to
``logs/trading/settlements.jsonl``) into the ``data/validator_outcomes.jsonl``
ledger that ``research.tournament.score_round_for_binary_challenger`` reads, so
the weekly ``sibyl-tournament-round@<domain>`` round scores real Brier
observations instead of recording DEGEN (``ic=None``) rounds forever.

Mirrors ``scripts/settle_crypto_cohort_outcomes.py`` (crypto's dedicated
settler), but the outcome source here is the already-settled settlements log
rather than a price-at-expiry recompute. Idempotent via a per-domain checkpoint;
off the trading hot path; run from a timer.

Usage::

    uv run python scripts/settle_binary_outcomes.py --domain economics --json
    uv run python scripts/settle_binary_outcomes.py --domain nhl \\
        --settlements-path logs/trading/settlements.jsonl \\
        --outcomes-path data/validator_outcomes.jsonl
"""

from __future__ import annotations

import argparse
import json
import logging

from sibyl.learning.settlement_outcome_projector import (
    BINARY_DOMAINS,
    DEFAULT_OUTCOMES_PATH,
    DEFAULT_SETTLEMENTS_PATH,
    project_domain_settlements,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("settle_binary_outcomes")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--domain",
        required=True,
        help=f"Binary domain to project (one of: {sorted(BINARY_DOMAINS)}).",
    )
    p.add_argument("--settlements-path", default=DEFAULT_SETTLEMENTS_PATH)
    p.add_argument("--outcomes-path", default=DEFAULT_OUTCOMES_PATH)
    p.add_argument(
        "--checkpoint-path",
        default=None,
        help="Defaults to <outcomes_dir>/settlement_outcomes_ckpt_<domain>.json.",
    )
    p.add_argument(
        "--model-id",
        default=None,
        help="Override the outcome row model_id (else: row's own, else domain default).",
    )
    p.add_argument("--json", action="store_true", help="Emit a JSON summary line.")
    args = p.parse_args(argv)

    if args.domain not in BINARY_DOMAINS:
        # Soft warning, not a hard error: crypto has its own settler, and an
        # operator may deliberately point this at another domain for a backfill.
        logger.warning(
            "domain %r is not in the standard binary set %s — projecting anyway",
            args.domain,
            sorted(BINARY_DOMAINS),
        )

    counts = project_domain_settlements(
        domain=args.domain,
        settlements_path=args.settlements_path,
        outcomes_path=args.outcomes_path,
        checkpoint_path=args.checkpoint_path,
        model_id=args.model_id,
    )
    logger.info("settle_binary_outcomes[%s]: %s", args.domain, counts)
    if args.json:
        print(json.dumps({"domain": args.domain, **counts}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
