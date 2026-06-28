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
import os
import sys
from typing import Any, Final

from sibyl.domains.equities.feature_catalog import under_used_features

logger = logging.getLogger(__name__)

DOMAIN: Final[str] = "equities"
PARENT_MODEL_ID: Final[str] = "equities_v7"
MODEL_DIR: Final[str] = "models/equities_v7"
DEFAULT_BUDGET: Final[int] = 5
DEFAULT_ROUNDS: Final[int] = 8

# ADR-021 Phase 0 — demote the dumbest exploration source.
#
# This deterministic proposer advances an ALPHABETICAL cursor through the
# under-used feature catalog (``under_used_features()`` is sorted-by-name) and
# registers the next ``--budget`` not-yet-proposed features as challengers. It
# has no exploit-what-won signal: it sweeps names in sorted order regardless of
# which prior challengers actually beat v7. That makes it the *dumbest* of the
# two challenger-feature sources (the other being the catalog-grounded LLM
# synthesizer in scripts/weekly_lessons_synthesis.py + the feature autopilot).
#
# Per ADR-021 Phase 0 (measurement-first flywheel cleanup) the WRITE path of
# this sweep is now DEACTIVATED BY DEFAULT so it is no longer the default
# challenger-feature driver. The LLM synthesizer stays the live candidate
# source. The code + tests are KEPT intact (reversible): flip it back on with
# ``--enable`` or ``SIBYL_UNDERUSED_SWEEP_ENABLED=1``, and ``--dry-run`` preview
# is always allowed (it never writes).
#
# TODO(ADR-021 Phase 3 — bandit): subordinate BOTH this deterministic sweep and
# the LLM synthesizer under a real exploration policy (a bandit that ranks
# under-used features by their realized tournament IC / posterior so we exploit
# what has won instead of marching alphabetically). When that lands, replace
# ``select_underused_batch``'s alphabetical cursor with the bandit's ranking and
# turn this default-off gate into the bandit's "deterministic-sweep" arm rather
# than a standalone driver. Hook point: ``select_underused_batch`` + ``main``.
_SWEEP_ENABLED_ENV: Final[str] = "SIBYL_UNDERUSED_SWEEP_ENABLED"
_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})


def _sweep_enabled(cli_flag: bool) -> bool:
    """Whether the sweep's WRITE path (register challengers + enqueue runs) is allowed.

    Default OFF (ADR-021 Phase 0): the alphabetical under-used sweep is no longer
    the default challenger driver. Enable per-run with ``--enable`` or by exporting
    ``SIBYL_UNDERUSED_SWEEP_ENABLED=1``. ``--dry-run`` preview bypasses this gate
    entirely (it never writes), so inspection stays friction-free.
    """
    if cli_flag:
        return True
    return os.environ.get(_SWEEP_ENABLED_ENV, "").strip().lower() in _TRUTHY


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
    p.add_argument(
        "--enable",
        action="store_true",
        help=(
            "Opt in to the WRITE path (register challengers + enqueue TOURNAMENT_RUNs). "
            "DEFAULT OFF per ADR-021 Phase 0 — the alphabetical under-used sweep is no "
            "longer the default challenger driver. Also enabled via "
            f"{_SWEEP_ENABLED_ENV}=1. (--dry-run preview needs no opt-in.)"
        ),
    )
    p.add_argument("--json", action="store_true", help="Emit a JSON summary line on stdout.")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    # ADR-021 Phase 0: deactivate the alphabetical-next-unused sweep as the
    # default driver. The WRITE path runs only when explicitly opted in; the
    # read-only --dry-run preview is always allowed. Exit early (before any
    # tournament/queue/catalog import) so the disabled default is fully
    # side-effect-free.
    if not (args.dry_run or _sweep_enabled(args.enable)):
        msg = (
            "under-used sweep DEACTIVATED by default (ADR-021 Phase 0) — it is no "
            "longer the default challenger-feature driver. The LLM synthesizer remains "
            f"the live candidate source. Re-enable with --enable or {_SWEEP_ENABLED_ENV}=1, "
            "or use --dry-run to preview the next batch."
        )
        logger.info(msg)
        print(f"sweep-disabled: {msg}")
        if args.json:
            print(
                json.dumps(
                    {"enabled": False, "dry_run": args.dry_run, "selected": [], "result": []}
                )
            )
        return 0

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
