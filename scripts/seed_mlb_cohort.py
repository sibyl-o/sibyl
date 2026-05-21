"""Seed the MLB tournament with the W5.3 cohort.

W5.3 of the 2026-05-20 activation roadmap. Mirrors
``scripts/seed_nfl_cohort.py`` for the MLB tournament.

Cohort members:

* ``mlb_v1`` — production XGBoost (~53 features). Baseline.
* ``mlb_v3`` — experimental XGBoost (~79 features). Candidate.
* ``mlb_bayesian_v1`` — hierarchical brms (statcast pitchers + team
  random effects). Decoupled from XGBoost feature pipeline.

Idempotent: re-running reports "already seeded" for each member that
already has a spec and exits 0.

Usage::

    uv run python scripts/seed_mlb_cohort.py                       # all 3
    uv run python scripts/seed_mlb_cohort.py --member mlb_v1
    uv run python scripts/seed_mlb_cohort.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Final

from sibyl.research.tournament import ChallengerSpec
from sibyl.research.tournament_registry import get_tournament

logger = logging.getLogger(__name__)

DOMAIN: Final[str] = "mlb"
PARENT_MODEL_ID: Final[str] = "mlb_v1"

# (model_id, model_kind, rationale)
COHORT: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "mlb_v1",
        "xgboost_binary",
        "Production XGBoost (~53 features) — baseline for cohort comparison.",
    ),
    (
        "mlb_v3",
        "xgboost_binary",
        "Experimental XGBoost (~79 features, includes statcast aggregates) — candidate.",
    ),
    (
        "mlb_bayesian_v1",
        "bayesian",
        "Hierarchical brms — pitcher random effects + park + weather. "
        "Sabermetric 3y decay half-life when retrained on 39,855 historical games.",
    ),
)


def _spec_for(model_id: str, kind: str, rationale: str) -> ChallengerSpec:
    return ChallengerSpec(
        name=model_id,
        parent_model_id=PARENT_MODEL_ID,
        model_id_filter=model_id,
        notes=(
            f"MLB cohort member ({kind}) — {rationale} "
            f"Scored only against validator-outcome rows whose model_id == "
            f"{model_id!r}. Will show n=0 until MLBCohortShadowDaemon writes "
            "decisions tagged with that model_id."
        ),
    )


def seed_member(model_id: str, kind: str, rationale: str, *, dry_run: bool = False) -> str:
    spec = _spec_for(model_id, kind, rationale)
    tournament = get_tournament(DOMAIN)
    if spec.name in tournament.state.challengers:
        return f"already-seeded:{model_id}"
    if dry_run:
        return f"would-seed:{model_id}@{tournament.state_path}"
    tournament.register_challenger(spec)
    return f"seeded:{model_id}@{tournament.state_path}"


def seed_all(model_ids: list[str], *, dry_run: bool = False) -> list[str]:
    by_id = {mid: (mid, kind, rationale) for mid, kind, rationale in COHORT}
    results: list[str] = []
    for mid in model_ids:
        if mid not in by_id:
            results.append(f"skip:{mid}=unknown_member")
            continue
        _, kind, rationale = by_id[mid]
        results.append(seed_member(mid, kind, rationale, dry_run=dry_run))
    return results


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--member",
        action="append",
        choices=[m for m, _k, _r in COHORT],
        help="Limit to one cohort member (repeatable). Default: all 3.",
    )
    p.add_argument("--dry-run", action="store_true", help="Report what would happen; no writes.")
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON summary line as the final stdout line (routine consumption).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    model_ids = args.member if args.member else [m for m, _k, _r in COHORT]
    results = seed_all(model_ids, dry_run=args.dry_run)
    for r in results:
        print(r)

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "members": model_ids,
                    "results": results,
                    "n_seeded": sum(1 for r in results if r.startswith("seeded:")),
                    "n_already": sum(1 for r in results if r.startswith("already-seeded:")),
                    "n_skipped": sum(1 for r in results if r.startswith("skip:")),
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
