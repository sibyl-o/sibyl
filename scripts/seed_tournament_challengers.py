"""Seed each domain's tournament with a canonical baseline challenger.

ADR-005 Stage 2 work: the per-domain Tournament substrate is fully wired
(see ``src/sibyl/research/tournament_registry.py``) but most domains have
no challengers registered yet, so their leaderboards stay empty and the
flywheel stays starved.

This script registers ONE baseline challenger per domain — one whose
spec inherits unmodified from the current production model. Its purpose
is substrate validation, not alpha discovery: once outcomes accumulate
in ``data/validator_outcomes.jsonl`` (or, for equities, in the walk-
forward IC pipeline), the leaderboard reflects the production model's
own real-time skill. Real challengers spawn from HYPOTHESIS tickets via
the existing scripts/hypothesis_to_tournament.py path.

Idempotent: re-running the script reports "already seeded" for each
domain that has the baseline registered and exits 0.

Usage:
    uv run python scripts/seed_tournament_challengers.py            # all 7
    uv run python scripts/seed_tournament_challengers.py --domain crypto
    uv run python scripts/seed_tournament_challengers.py --dry-run

Why one canonical baseline per domain:
- It gives the rank cron something to score against next time it runs
- It makes the per-challenger ``model_id_filter`` chain testable end-to-end
- Once shadow-promotion lands (Stage 4), the baseline serves as the
  control variable that v8d / crypto_v17 must out-score by ADR-004 §7's
  promotion margins.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Final

from sibyl.research.tournament import ChallengerSpec
from sibyl.research.tournament_registry import SUPPORTED_DOMAINS, get_tournament

logger = logging.getLogger(__name__)


# Per-domain parent model. Kept in this script (not the registry module)
# because the choice of "canonical baseline" is policy, not infrastructure
# — changing equities to v8 someday is a config decision, not a
# refactor. Update here when production primary changes per ADR.
DOMAIN_PARENT_MODEL: Final[dict[str, str]] = {
    "equities": "equities_v7",
    "crypto": "crypto_v16b",
    "nfl": "nfl_v3",
    "mlb": "mlb_v1",
    "nhl": "nhl_v1",
    "weather": "weather_v2",
    # economics_bayesian_v3 is the latest Bayesian variant. CLAUDE.md
    # describes it as production despite the registry having marked
    # it deprecated alongside v1/v2 — the registry/CLAUDE.md drift
    # itself is on the ADR-005 Stage 2 list of things to reconcile.
    # Pick v3 for the seed; reconciling the registry is a separate PR.
    "economics": "economics_bayesian_v3",
}


def _baseline_name(parent_model_id: str) -> str:
    """Canonical challenger name. Convention: ``<parent>_baseline``."""
    return f"{parent_model_id}_baseline"


def _baseline_notes(domain: str, parent_model_id: str) -> str:
    return (
        f"Canonical baseline for {domain}. Scores against outcomes where "
        f"model_id == {parent_model_id!r} so the leaderboard reflects the "
        "production model's actual real-time skill once outcomes accumulate. "
        "Substrate validation for the per-challenger model_id_filter chain "
        "(ADR-005 Stage 2). Seeded by scripts/seed_tournament_challengers.py — "
        "real challengers spawn from HYPOTHESIS tickets, not from this script."
    )


def seed_domain(domain: str, *, dry_run: bool = False) -> str:
    """Seed one domain. Returns a single-line status string."""
    if domain not in SUPPORTED_DOMAINS:
        return f"skip:{domain}=unsupported"
    parent = DOMAIN_PARENT_MODEL.get(domain)
    if parent is None:
        return f"skip:{domain}=no_parent_mapping"

    tournament = get_tournament(domain)
    name = _baseline_name(parent)

    if name in tournament.state.challengers:
        return f"already-seeded:{domain}={name}"

    if dry_run:
        return f"would-seed:{domain}={name}@{tournament.state_path}"

    spec = ChallengerSpec(
        name=name,
        parent_model_id=parent,
        notes=_baseline_notes(domain, parent),
    )
    tournament.register_challenger(spec)
    return f"seeded:{domain}={name}@{tournament.state_path}"


def seed_all(domains: list[str], *, dry_run: bool = False) -> list[str]:
    return [seed_domain(d, dry_run=dry_run) for d in domains]


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--domain",
        action="append",
        choices=sorted(SUPPORTED_DOMAINS),
        help="Limit to one domain (repeatable). Default: all 7.",
    )
    p.add_argument("--dry-run", action="store_true", help="Report what would happen; no writes.")
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON line as the final stdout line (for routine consumption).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    # Default to the model-seedable domains (those with a canonical parent
    # model). Continuous-PnL tournaments (futures/commodity, WS-FLY) are
    # registered + scorable but aren't model-seeded here — their challengers
    # spawn from the flywheel (MTM-anomaly → HYPOTHESIS ticket), so iterating
    # all SUPPORTED_DOMAINS would just soft-skip them.
    domains = args.domain if args.domain else sorted(DOMAIN_PARENT_MODEL)
    results = seed_all(domains, dry_run=args.dry_run)

    for r in results:
        print(r)

    if args.json:
        # One JSON summary line as the last stdout line, so claude routines
        # can `tail -1 | jq` it.
        summary = {
            "dry_run": args.dry_run,
            "domains": domains,
            "results": results,
            "n_seeded": sum(1 for r in results if r.startswith("seeded:")),
            "n_already": sum(1 for r in results if r.startswith("already-seeded:")),
            "n_skipped": sum(1 for r in results if r.startswith("skip:")),
        }
        print(json.dumps(summary))

    return 0


if __name__ == "__main__":
    sys.exit(main())
