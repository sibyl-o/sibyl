"""Deterministic proposer: sweep v7's under-used features into computable challengers.

Approach **B** of the "synthesizer emits computable features" feature. The LLM
synthesizer (catalog-grounded, approach A) is one producer of computable
challengers; this is the deterministic complement. v7 trains on 97 of the ~325
extractor features — the other ~254 are **under-used** (computable but pruned).
Re-including one is a real, testable hypothesis ("does feature X add signal v7
left on the table?"). This script sweeps the under-used set into
``feature_additions`` challengers, ``--budget`` at a time, idempotently, so the
slice-2/3 train-on-demand path trains + scores each on merit.

Direct registration (mirrors ``scripts/seed_equities_challenger.py``): each
selected feature becomes a ``ChallengerSpec(feature_additions=[feature])`` + a
``TOURNAMENT_RUN`` ticket. The features are computable by construction (drawn
from the catalog oracle), so they need no emission-time validation — and the
slice-3 score-time guard remains the backstop.

Usage::

    # Propose the next 5 under-used features (idempotent sweep)
    uv run python scripts/propose_underused_equities_features.py

    # Preview without writing
    uv run python scripts/propose_underused_equities_features.py --dry-run --budget 10
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any, Final

from sibyl.domains.equities.feature_catalog import under_used_features

logger = logging.getLogger(__name__)

DOMAIN: Final[str] = "equities"
PARENT_MODEL_ID: Final[str] = "equities_v7"
MODEL_DIR: Final[str] = "models/equities_v7"
DEFAULT_BUDGET: Final[int] = 5
DEFAULT_ROUNDS: Final[int] = 8


def select_underused_batch(
    under_used: list[str], *, already_proposed: set[str], budget: int
) -> list[str]:
    """The next ``budget`` under-used features not yet proposed (deterministic).

    ``under_used`` is already sorted (catalog oracle), so the sweep is
    reproducible: successive runs advance through the space, skipping what has
    been proposed, until the ~254 features are exhausted.
    """
    out: list[str] = []
    for f in under_used:
        if len(out) >= budget:
            break
        if f not in already_proposed:
            out.append(f)
    return out


def _already_proposed(tournament: Any) -> set[str]:
    """Every feature already carried by an existing challenger's feature_additions."""
    proposed: set[str] = set()
    for spec in tournament.state.challengers.values():
        for f in spec.get("feature_additions") or []:
            proposed.add(str(f))
    return proposed


def propose(
    features: list[str],
    *,
    tournament: Any,
    queue: Any,
    rounds: int = DEFAULT_ROUNDS,
    dry_run: bool = False,
) -> list[str]:
    """Register an additions challenger + TOURNAMENT_RUN per feature. Returns status lines."""
    from sibyl.research.tournament import ChallengerSpec

    lines: list[str] = []
    for feature in features:
        name = f"add-{feature}"
        if name in tournament.state.challengers:
            lines.append(f"already-proposed:{name}")
            continue
        spec = ChallengerSpec(
            name=name,
            parent_model_id=PARENT_MODEL_ID,
            feature_additions=[feature],
            notes=(
                f"Deterministic proposer: re-include under-used feature {feature!r} "
                f"(computable, pruned from {PARENT_MODEL_ID}). Trained + scored on merit "
                "via slice-2/3 train-on-demand. From propose_underused_equities_features.py."
            ),
        )
        if dry_run:
            lines.append(f"would-propose:{name}  feature_additions=[{feature}]  rounds={rounds}")
            continue
        try:
            tournament.register_challenger(spec)
        except ValueError as exc:
            # register_challenger raises on capacity (max_active) or name collision.
            # Capacity → stop the sweep (slots free on the weekly prune; nothing
            # else can register). Other → skip this one, keep sweeping. Mirrors
            # materialize_one / run()'s capacity handling.
            if "max_active" in str(exc).lower():
                logger.info("tournament at capacity — stopping sweep (%s)", exc)
                lines.append(f"at-capacity:{name}  {exc}")
                break
            logger.info("register_challenger refused %r (%s) — skipping", name, exc)
            lines.append(f"register-refused:{name}  {exc}")
            continue
        try:
            ticket_id = int(
                queue.enqueue(
                    "TOURNAMENT_RUN",
                    {
                        "challenger_name": name,
                        "domain": DOMAIN,
                        "rounds": rounds,
                        "feature_additions": [feature],
                        "parent_model_id": PARENT_MODEL_ID,
                        "model_dir": MODEL_DIR,
                    },
                )
            )
            lines.append(f"proposed:{name}  feature_additions=[{feature}]  run_ticket={ticket_id}")
        except Exception as exc:  # noqa: BLE001 — challenger registered; enqueue is recoverable
            logger.warning("challenger %r registered but enqueue failed: %s", name, exc)
            lines.append(f"proposed-no-ticket:{name}  enqueue_error={exc}")
    return lines


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--budget",
        type=int,
        default=DEFAULT_BUDGET,
        metavar="N",
        help=f"Max challengers to propose this pass (default: {DEFAULT_BUDGET}).",
    )
    p.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_ROUNDS,
        help=f"TOURNAMENT_RUN rounds to request (default: {DEFAULT_ROUNDS}).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the batch; do not register challengers or enqueue tickets.",
    )
    p.add_argument("--json", action="store_true", help="Emit a JSON summary line on stdout.")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    under_used = under_used_features(MODEL_DIR)
    if not under_used:
        logger.error("no under-used features found (catalog == v7?) — nothing to propose")
        return 1

    from sibyl.research.queue import ResearchQueue
    from sibyl.research.tournament_registry import get_tournament

    tournament = get_tournament(DOMAIN)
    already = _already_proposed(tournament)
    batch = select_underused_batch(under_used, already_proposed=already, budget=args.budget)

    logger.info(
        "under_used=%d  already_proposed=%d  budget=%d  selecting=%d  dry_run=%s",
        len(under_used),
        len(already),
        args.budget,
        len(batch),
        args.dry_run,
    )
    if not batch:
        print("nothing-to-propose: all under-used features already proposed")
        if args.json:
            print(json.dumps({"dry_run": args.dry_run, "selected": [], "result": []}))
        return 0

    queue = None if args.dry_run else ResearchQueue()
    result = propose(
        batch, tournament=tournament, queue=queue, rounds=args.rounds, dry_run=args.dry_run
    )
    for line in result:
        print(line)
    if args.json:
        print(json.dumps({"dry_run": args.dry_run, "selected": batch, "result": result}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
