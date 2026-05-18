"""Seed the NFL tournament with the W5.1 cohort (XGBoost + Bayesian).

W5.1 of the 2026-05-18 activation roadmap. Mirrors
``scripts/seed_crypto_v17_cohort.py`` but for the NFL tournament. The
crypto cohort is 5 deep-learning architectures; the NFL cohort is the
domain's actually-shipped tabular models:

* ``nfl_v3`` — production XGBoost (418 features, 61.8% acc) — the
  baseline. Registered as ChallengerSpec so its leaderboard line is
  visible alongside challengers.
* ``nfl_v4`` — candidate XGBoost (92-feature reduced set), already in
  the registry as ``status=experimental``.
* ``nfl_bayesian`` — hierarchical brms model (32-team random effects)
  trained via ``src/sibyl/domains/nfl/bayesian/train_nfl.R``. Re-trained
  on 2024+2025 seasons before the cohort daemon starts firing.

Per-challenger inference happens via
:class:`sibyl.domains.nfl.cohort_shadow.NFLCohortShadowRunner` —
``model_id_filter`` scopes each leaderboard row to validator-outcome
rows tagged with that specific model.

Idempotent: re-running reports "already seeded" for each member that
already has a spec and exits 0.

Usage::

    uv run python scripts/seed_nfl_cohort.py                     # all 3
    uv run python scripts/seed_nfl_cohort.py --member nfl_v3
    uv run python scripts/seed_nfl_cohort.py --dry-run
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

DOMAIN: Final[str] = "nfl"
PARENT_MODEL_ID: Final[str] = "nfl_v3"

# (model_id, model_kind, rationale)
# Each member must have a corresponding model registered in models/registry.json
# before the cohort daemon can load it. Bayesian also requires the brms
# trainer to have written models/<model_id>/bayesian/posterior.json.
COHORT: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "nfl_v3",
        "xgboost_binary",
        "Production XGBoost (418 features, 61.8% acc) — baseline for cohort comparison.",
    ),
    (
        "nfl_v4",
        "xgboost_binary",
        "Candidate XGBoost (92-feature reduced set) — experimental status in registry.",
    ),
    (
        "nfl_bayesian",
        "bayesian",
        "Hierarchical brms model — 32 team random effects + spread + rest + injury_load.",
    ),
)


def _spec_for(model_id: str, kind: str, rationale: str) -> ChallengerSpec:
    """Build the ChallengerSpec for one cohort member.

    Convention: challenger name == model_id so the leaderboard and
    registry line up without indirection. ``model_id_filter`` keys the
    scorer onto the per-row metadata stamp written by the cohort
    shadow runner.
    """
    return ChallengerSpec(
        name=model_id,
        parent_model_id=PARENT_MODEL_ID,
        model_id_filter=model_id,
        notes=(
            f"NFL cohort member ({kind}) — {rationale} "
            f"Scored only against validator-outcome rows whose model_id == "
            f"{model_id!r}. Will show n=0 until NFLCohortShadowDaemon writes "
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
