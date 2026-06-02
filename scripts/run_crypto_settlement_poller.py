#!/usr/bin/env python3
"""Run one crypto shadow-settlement poll pass — closes the cohort flywheel.

Reads Kalshi's authoritative ``result`` for each settle-due crypto contract in
``validator_decisions.jsonl`` and appends deduped outcome rows to
``validator_outcomes.jsonl`` so ``score_round_for_binary_challenger`` can score
the v17 cohort. Designed as a systemd-oneshot fired by a daily timer (must run
inside the ~2-3d window before Kalshi 404s settled markets).

Usage:
    python scripts/run_crypto_settlement_poller.py \
        [--decisions data/validator_decisions.jsonl] \
        [--outcomes data/validator_outcomes.jsonl] \
        [--cache data/settled_crypto_results.jsonl]
"""

from __future__ import annotations

import argparse
import logging
import sys

from sibyl.domains.crypto.settlement_poller import (
    DEFAULT_CACHE_PATH,
    DEFAULT_DECISIONS_PATH,
    DEFAULT_OUTCOMES_PATH,
    run_poll_sync,
)

logger = logging.getLogger("crypto_settlement_poller")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--decisions", default=DEFAULT_DECISIONS_PATH)
    parser.add_argument("--outcomes", default=DEFAULT_OUTCOMES_PATH)
    parser.add_argument("--cache", default=DEFAULT_CACHE_PATH)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    result = run_poll_sync(
        decisions_path=args.decisions,
        outcomes_path=args.outcomes,
        cache_path=args.cache,
    )
    logger.info(
        "crypto settlement poll: candidates=%d settled=%d outcomes_written=%d "
        "pending=%d not_found=%d errors=%d",
        result.n_candidates,
        result.n_settled,
        result.n_outcomes_written,
        result.n_pending,
        result.n_not_found,
        len(result.errors),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
