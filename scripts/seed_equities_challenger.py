"""Seed a computable feature-subset challenger into the equities tournament.

The live flywheel (ADR-005) scores only ``hyp-*`` challengers today — all of
which have empty ``feature_additions`` lists and cannot be scored because
feature-additions training (slice 2/3) is not yet wired.  This script seeds a
``feature_subset`` challenger instead: a strict subset of v7's REAL feature
names, scored today via score-time ablation in ``score_round_for_challenger``.

The ``feature_subset`` field is load-bearing: ``tournament_registry.py``'s
``_equities_scorer`` already reads it from the TOURNAMENT_RUN payload and passes
it to ``score_round_for_challenger``, which masks the model's features at score
time.  The challenger therefore produces a *different* IC from the v7 baseline
— proving the flywheel can score and promote on merit.

What this script does:
  * Loads v7's real ``feature_names.json`` (97 features).
  * Builds a ``feature_subset`` by dropping the ``--drop-bottom N`` lowest-importance
    features (from ``feature_importance.json``), or reads a custom subset from
    ``--subset-file``.
  * Registers the challenger via ``EquityTournament.register_challenger``.
  * Enqueues a ``TOURNAMENT_RUN`` ticket (picked up by the weekly round runner).
  * ``--dry-run``: prints the spec without writing anything.

Usage::

    # Drop the 20 least-important v7 features (default name)
    uv run python scripts/seed_equities_challenger.py

    # Custom subset from a file (one feature per line)
    uv run python scripts/seed_equities_challenger.py --subset-file features.txt

    # Preview without writing
    uv run python scripts/seed_equities_challenger.py --dry-run

    # Custom challenger name + rounds
    uv run python scripts/seed_equities_challenger.py \\
        --name v7-drop-bottom10 --drop-bottom 10 --rounds 12
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Final

logger = logging.getLogger(__name__)

DOMAIN: Final[str] = "equities"
PARENT_MODEL_ID: Final[str] = "equities_v7"
MODEL_DIR: Final[str] = "models/equities_v7"
DEFAULT_NAME: Final[str] = "v7-drop-bottom20"
DEFAULT_DROP_BOTTOM: Final[int] = 20
DEFAULT_ROUNDS: Final[int] = 8


def load_v7_feature_names(model_dir: str = MODEL_DIR) -> list[str]:
    """Load v7's feature_names.json.  Raises FileNotFoundError if absent."""
    path = Path(model_dir) / "feature_names.json"
    with open(path) as f:
        names: list[str] = json.load(f)
    if not names:
        raise ValueError(f"feature_names.json is empty at {path}")
    return names


def load_v7_feature_importances(model_dir: str = MODEL_DIR) -> dict[str, float] | None:
    """Load v7's feature_importance.json (dict of name → score).

    Returns None if the file does not exist, so callers can fall back.
    """
    path = Path(model_dir) / "feature_importance.json"
    if not path.exists():
        return None
    with open(path) as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        logger.warning("feature_importance.json has unexpected format %s; ignoring", type(raw))
        return None
    return {str(k): float(v) for k, v in raw.items()}


def build_feature_subset(
    feature_names: list[str],
    *,
    drop_bottom: int,
    importances: dict[str, float] | None,
) -> list[str]:
    """Return a strict non-empty subset of *feature_names*.

    Strategy (``--drop-bottom N``):
    - If ``importances`` is available, sort by ascending importance, drop the
      bottom-N (least important) features.
    - If ``importances`` is absent, fall back to dropping the last-N entries
      in ``feature_names`` with a clear log line (order in the JSON is the
      trainer's column order — tail features tend to be the newer/noisier ones).

    Raises ``ValueError`` if the result would be empty or equal to the full set.
    """
    if drop_bottom <= 0:
        raise ValueError(f"--drop-bottom must be ≥ 1, got {drop_bottom}")
    if drop_bottom >= len(feature_names):
        raise ValueError(
            f"--drop-bottom {drop_bottom} ≥ total feature count {len(feature_names)}; "
            "subset would be empty"
        )

    if importances is not None:
        # Sort ascending by importance; features absent from the importance map
        # get score 0.0 so they are dropped first (conservative).
        sorted_by_importance = sorted(feature_names, key=lambda f: importances.get(f, 0.0))
        to_drop = set(sorted_by_importance[:drop_bottom])
        logger.info(
            "dropping bottom-%d features by importance: %s",
            drop_bottom,
            sorted(to_drop),
        )
    else:
        # Fall back: drop the trailing N entries in feature_names order.
        to_drop = set(feature_names[-drop_bottom:])
        logger.warning(
            "feature_importance.json not found; falling back to dropping last %d "
            "entries of feature_names: %s",
            drop_bottom,
            sorted(to_drop),
        )

    subset = [f for f in feature_names if f not in to_drop]
    if not subset:
        raise ValueError("feature_subset is empty after dropping; check --drop-bottom")
    if set(subset) == set(feature_names):
        raise ValueError("feature_subset equals full feature set; nothing was dropped")
    return subset


def build_feature_subset_from_file(
    feature_names: list[str],
    subset_file: str,
) -> list[str]:
    """Read a custom subset from *subset_file* (one feature per line).

    Every name in the file must exist in *feature_names* (no invented names).
    Raises ``ValueError`` on violations.
    """
    path = Path(subset_file)
    raw = [line.strip() for line in path.read_text().splitlines() if line.strip()]
    if not raw:
        raise ValueError(f"--subset-file {subset_file!r} is empty")

    known = set(feature_names)
    invented = [f for f in raw if f not in known]
    if invented:
        raise ValueError(
            f"--subset-file contains feature names not in v7's feature_names.json: {invented}"
        )
    if set(raw) == known:
        raise ValueError("--subset-file equals full feature set; subset must be strict")

    # Preserve the order from feature_names (not the file) for reproducibility.
    subset = [f for f in feature_names if f in set(raw)]
    if not subset:
        raise ValueError(
            "--subset-file produced an empty subset after intersection with v7 features"
        )
    return subset


def seed_challenger(
    name: str,
    feature_subset: list[str],
    *,
    rounds: int = DEFAULT_ROUNDS,
    dry_run: bool = False,
    model_dir: str = MODEL_DIR,
) -> str:
    """Register the challenger and enqueue its TOURNAMENT_RUN ticket.

    Returns a one-line status string (mirroring seed_crypto_v17_cohort.py style).
    """
    from sibyl.research.tournament import ChallengerSpec
    from sibyl.research.tournament_registry import get_tournament

    tournament = get_tournament(DOMAIN)

    # Guard: already registered → print and exit, don't crash.
    if name in tournament.state.challengers:
        return f"already-seeded:{name}"

    spec = ChallengerSpec(
        name=name,
        parent_model_id=PARENT_MODEL_ID,
        feature_subset=feature_subset,
        notes=(
            f"Seeded computable subset challenger to prove the live flywheel scores+promotes "
            f"on merit.  Feature subset: {len(feature_subset)} of {model_dir} features "
            f"(dropped {PARENT_MODEL_ID} least-important features at score time via ablation). "
            f"Registered by scripts/seed_equities_challenger.py."
        ),
    )

    if dry_run:
        return (
            f"would-seed:{name}  parent={PARENT_MODEL_ID}  "
            f"subset_size={len(feature_subset)}  rounds={rounds}"
        )

    tournament.register_challenger(spec)

    # Enqueue the TOURNAMENT_RUN ticket — mirrors hypothesis_to_tournament.py:399-409.
    # The equities scorer reads feature_subset from the payload
    # (see tournament_registry._equities_scorer) and passes it to
    # score_round_for_challenger for mask-at-score-time ablation.
    try:
        from sibyl.research.queue import ResearchQueue

        queue = ResearchQueue()
        run_ticket_id = int(
            queue.enqueue(
                "TOURNAMENT_RUN",
                {
                    "challenger_name": name,
                    "domain": DOMAIN,
                    "rounds": rounds,
                    "feature_subset": feature_subset,
                    "parent_model_id": PARENT_MODEL_ID,
                    "model_dir": model_dir,
                },
            )
        )
        logger.info("enqueued TOURNAMENT_RUN ticket %d for challenger %s", run_ticket_id, name)
        return (
            f"seeded:{name}@{tournament.state_path}  "
            f"subset_size={len(feature_subset)}  "
            f"tournament_run_ticket={run_ticket_id}"
        )
    except Exception as exc:  # noqa: BLE001 — enqueue failure is recoverable
        # Challenger is registered; enqueue failure is recoverable (operator
        # can re-run with --dry-run False to re-enqueue, or enqueue manually).
        logger.warning("challenger %r registered but TOURNAMENT_RUN enqueue failed: %s", name, exc)
        return (
            f"seeded-no-ticket:{name}@{tournament.state_path}  "
            f"subset_size={len(feature_subset)}  enqueue_error={exc}"
        )


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--name",
        default=DEFAULT_NAME,
        help=(
            f"Challenger name (default: {DEFAULT_NAME!r}). "
            "Must be alphanumeric + hyphens/underscores."
        ),
    )

    subset_group = p.add_mutually_exclusive_group()
    subset_group.add_argument(
        "--drop-bottom",
        type=int,
        default=DEFAULT_DROP_BOTTOM,
        metavar="N",
        help=(
            f"Drop the N least-important v7 features to form the subset "
            f"(default: {DEFAULT_DROP_BOTTOM}).  Uses feature_importance.json if present, "
            "else falls back to dropping the last N entries of feature_names.json."
        ),
    )
    subset_group.add_argument(
        "--subset-file",
        metavar="PATH",
        help=(
            "Path to a file with one feature name per line "
            "(custom subset, overrides --drop-bottom)."
        ),
    )

    p.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_ROUNDS,
        help=f"Number of TOURNAMENT_RUN rounds to request (default: {DEFAULT_ROUNDS}).",
    )
    p.add_argument(
        "--model-dir",
        default=MODEL_DIR,
        help=f"Path to the v7 model directory (default: {MODEL_DIR!r}).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the spec + subset size; do not write tournament state or enqueue a ticket.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit a single JSON summary line on stdout (for routine consumption).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    # Load v7 feature names (required; fails fast if model_dir is missing).
    try:
        feature_names = load_v7_feature_names(args.model_dir)
    except FileNotFoundError as exc:
        logger.error("could not load v7 feature names: %s", exc)
        return 1

    # Build the subset.
    if args.subset_file:
        try:
            feature_subset = build_feature_subset_from_file(feature_names, args.subset_file)
        except ValueError as exc:
            logger.error("--subset-file error: %s", exc)
            return 1
    else:
        importances = load_v7_feature_importances(args.model_dir)
        try:
            feature_subset = build_feature_subset(
                feature_names,
                drop_bottom=args.drop_bottom,
                importances=importances,
            )
        except ValueError as exc:
            logger.error("feature subset error: %s", exc)
            return 1

    logger.info(
        "challenger=%s  parent=%s  total_features=%d  subset_size=%d  rounds=%d  dry_run=%s",
        args.name,
        PARENT_MODEL_ID,
        len(feature_names),
        len(feature_subset),
        args.rounds,
        args.dry_run,
    )

    result = seed_challenger(
        args.name,
        feature_subset,
        rounds=args.rounds,
        dry_run=args.dry_run,
        model_dir=args.model_dir,
    )
    print(result)

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "name": args.name,
                    "parent_model_id": PARENT_MODEL_ID,
                    "total_features": len(feature_names),
                    "subset_size": len(feature_subset),
                    "rounds": args.rounds,
                    "result": result,
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
