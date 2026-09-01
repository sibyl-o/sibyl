#!/usr/bin/env python3
"""Seed the crypto LLM-feature challenger + report accrual maturity.

Flywheel actuation close (2026-07-23): the WS2-A accrual log
(``data/crypto/llm_signal_snapshots.jsonl``) records exactly what the serve
path handed the extractor, and ``llm_signals/training_join.py`` is its
training-side consumer. This script closes the LOOP end of that seam:

1. Registers the ``crypto_v16b_llm`` :class:`ChallengerSpec` into the crypto
   tournament (idempotent, the v17-cohort ``model_id_filter`` pattern) — the
   spec sits dormant, scoring n=0, until a model registers under that id, so
   the leaderboard and the trainer line up on day one.
2. Prints the pre-registered maturity gate's verdict
   (``training_join.accrual_status``). NOT_READY for the first ~4 weeks after
   key provisioning (2026-07-22) is the gate WORKING, not a failure: training
   earlier would encode the #1363 train/serve skew on a degenerate window.

Exit codes (cron/timer contract):
    0  NOT_READY (or seeded/no-op) — nothing to do yet, come back next week
    2  READY — the accrual is mature; run the printed train command
    1  real error

The train step itself is deliberately NOT auto-executed here: training is a
multi-hour GPU/CPU job with its own review gate, and the maturity flip is
worth an operator's eyes on the accrual stats before burning the compute.
The exit-2 signal + printed command make the hand-off one line.

Usage:
    python scripts/seed_crypto_llm_challenger.py            # seed + status
    python scripts/seed_crypto_llm_challenger.py --check    # status only
    python scripts/seed_crypto_llm_challenger.py --dry-run  # print, no writes
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Final

from sibyl.domains.crypto.llm_signals.training_join import accrual_status
from sibyl.research.tournament import ChallengerSpec
from sibyl.research.tournament_registry import get_tournament

DOMAIN: Final[str] = "crypto"
PARENT_MODEL_ID: Final[str] = "crypto_v16b"
CHALLENGER_MODEL_ID: Final[str] = "crypto_v16b_llm"

# The 12 dark features this challenger exists to consume (extractor
# _llm_signal_features output names). Recorded on the spec for the
# hypothesis→leaderboard provenance chain.
LLM_FEATURE_ADDITIONS: Final[list[str]] = [
    "llm_news_sentiment",
    "llm_news_confidence",
    "llm_event_count",
    "llm_regime_risk_on",
    "llm_regime_risk_off",
    "llm_regime_regulatory_fear",
    "llm_regime_neutral",
    "llm_event_severity",
    "llm_event_type_encoded",
    "llm_event_recency_hours",
    "llm_social_sentiment",
    "llm_social_momentum",
]

TRAIN_COMMAND: Final[str] = (
    "uv run sibyl train crypto --target outcome  "
    "# + llm_signal_lookup wiring per docs/superpowers/plans/"
    "2026-07-23-flywheel-actuation-close.md — train with "
    "generate_samples(llm_signal_lookup=LlmSignalLookup(load_snapshots())) "
    f"and register the artifact as {CHALLENGER_MODEL_ID!r}"
)


def _spec() -> ChallengerSpec:
    return ChallengerSpec(
        name=CHALLENGER_MODEL_ID,
        parent_model_id=PARENT_MODEL_ID,
        model_id_filter=CHALLENGER_MODEL_ID,
        feature_additions=list(LLM_FEATURE_ADDITIONS),
        # NOT a dl_expert: v16b-architecture XGB + 12 extra features. The
        # ADR-005 §5 DL preconditions do not apply; the standard strict gate
        # (Brier-skill vs baseline + WS1 live_confirmation) does.
        tags=["llm_features"],
        notes=(
            "WS2-A LLM-feature challenger — v16b architecture + the 12 llm_* "
            "features, trained on the served-snapshot accrual log via the "
            "training_join backward as-of lookup (train==serve parity). "
            "Scores n=0 until the trainer registers a model under "
            f"{CHALLENGER_MODEL_ID!r}; substrate registration is intentional "
            "(v17-cohort pattern) so the leaderboard and trainer line up on "
            "day one. Maturity-gated: see training_join.accrual_status."
        ),
    )


def seed(*, dry_run: bool = False) -> str:
    spec = _spec()
    tournament = get_tournament(DOMAIN)
    if spec.name in tournament.state.challengers:
        return f"already-seeded:{spec.name}"
    if dry_run:
        return f"would-seed:{spec.name}@{tournament.state_path}"
    tournament.register_challenger(spec)
    return f"seeded:{spec.name}@{tournament.state_path}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Accrual status only — skip the (idempotent) spec registration",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print actions, write nothing")
    args = parser.parse_args(argv)

    seed_result = "skipped:--check"
    if not args.check:
        try:
            seed_result = seed(dry_run=args.dry_run)
        except Exception as exc:  # noqa: BLE001 — report, don't stack-trace cron
            print(f"[llm-challenger] seed FAILED: {exc}", file=sys.stderr)
            return 1
    print(f"[llm-challenger] {seed_result}")

    status = accrual_status()
    print(f"[llm-challenger] {status.summary()}")
    if status.ready:
        print(f"[llm-challenger] READY — train + register: {TRAIN_COMMAND}")

    # JSON last line for cron consumers (matches the repo's routine contract).
    print(
        json.dumps(
            {
                "seed": seed_result,
                "ready": status.ready,
                "span_days": round(status.span_days, 2),
                "differentiated_rows": status.n_rows_differentiated,
                "rows_kept": status.n_rows_kept,
            }
        )
    )
    return 42 if status.ready else 0


if __name__ == "__main__":
    sys.exit(main())
