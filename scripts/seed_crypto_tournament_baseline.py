#!/usr/bin/env python3
"""Register a single canonical baseline challenger in CryptoTournament.

End-to-end validation of the per-challenger model_id substrate (commit
4c1e91b4): registers ``crypto_v16b_baseline``, a challenger that scores
exclusively against outcomes tagged with ``model_id == "crypto_v16b"``.
Once paper-crypto generates settled outcomes, the next tournament round
will produce the first non-degenerate Brier-skill score for the
production model.

Why only one challenger and not the original 6-variant cohort:
the model_id_filter substrate is in place, but per-challenger
*inference* is not — registering 6 differentiated names without a
training pipeline that produces 6 different prediction streams would
just create 6 identical leaderboard entries (or 5 empty + 1 baseline).
That's theater, not signal. This script registers the one challenger
we can honestly score today; the remaining 5 wait on a per-challenger
training pipeline (separate workstream).

Idempotent: safely re-runnable. The Tournament rejects duplicate
challenger names, which the script catches and logs.

Usage:
    uv run python scripts/seed_crypto_tournament_baseline.py
"""

from __future__ import annotations

import logging
import sys

from sibyl.research.tournament import ChallengerSpec
from sibyl.research.tournament_registry import get_tournament

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("seed_crypto_tournament_baseline")

CHALLENGER_NAME = "crypto_v16b_baseline"
PARENT_MODEL_ID = "crypto_v16b"


def main() -> int:
    tournament = get_tournament("crypto")
    spec = ChallengerSpec(
        name=CHALLENGER_NAME,
        parent_model_id=PARENT_MODEL_ID,
        notes=(
            "Canonical baseline. Scores against outcomes where model_id == "
            "'crypto_v16b' so the leaderboard reflects the production "
            "model's actual real-time Brier-skill once outcomes "
            "accumulate. Substrate validation for the per-challenger "
            "model_id_filter chain (commit 4c1e91b4)."
        ),
    )

    try:
        tournament.register_challenger(spec)
    except ValueError as exc:
        # Duplicate name (already registered) is the expected idempotent
        # case — log and exit clean. Other ValueErrors (e.g. capacity
        # exceeded) escape with non-zero so the operator sees them.
        msg = str(exc).lower()
        if "already" in msg or "duplicate" in msg:
            logger.info("challenger %r already registered — no-op", CHALLENGER_NAME)
            return 0
        logger.error("failed to register %r: %s", CHALLENGER_NAME, exc)
        return 1

    logger.info(
        "registered crypto challenger %r (parent=%s). The "
        "TOURNAMENT_RUN payload should set model_id_filter=%r so the "
        "scorer counts only outcomes tagged with that model_id.",
        CHALLENGER_NAME,
        PARENT_MODEL_ID,
        PARENT_MODEL_ID,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
