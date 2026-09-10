"""Seed the crypto tournament with the v17 DL-architecture cohort.

Closes plan item #2 (12-followups.md #26): the crypto tournament has
substrate end-to-end + a single canonical baseline (registered by
``scripts/seed_tournament_challengers.py``), but no challengers. ADR-005
Stage 2 calls for at least 5 differentiated deep-learning architectures
competing per round: TFT, Mamba, iTransformer, KAN, WaveNet — all of
which already have trainer modules in ``src/sibyl/domains/crypto/``.

This script registers one :class:`ChallengerSpec` per architecture into
the crypto :class:`Tournament`, each with a ``model_id_filter`` that
scopes its leaderboard line to validator-outcome rows tagged with that
specific model. The score becomes a real per-architecture Brier-skill
measurement once outcomes accumulate (the producer side — extending
``record_decision`` / ``_build_outcome_row`` to surface ``model_id``
from ``signal.metadata`` — ships alongside this in the same PR).

What does NOT ship here:
  * Actual training of the 5 architectures (each is its own L-sized
    effort; the trainers exist as code but produce no registered models
    yet — see ``src/sibyl/domains/crypto/{tft,mamba,itransformer,kan,
    wavenet}_trainer.py``).
  * Routing predictions from each trained model into the production
    decision path. That's deferred to the next phase; today the cohort
    challengers will show ``n=0 (insufficient)`` until a trainer
    actually writes signals with the matching ``model_id``.

What DOES ship:
  * Substrate registration so the leaderboard's challenger list reflects
    ADR-005's intent.
  * A predictable mapping from challenger name → model_id, so when each
    trainer lands the produced model_id is unambiguous.

Idempotent + reconciling: re-running reports "already-seeded" for each
architecture whose spec already matches, "retagged" if it repaired drifted
tags (e.g. a spec seeded before the dl_expert tag existed), and exits 0.

Usage::

    uv run python scripts/seed_crypto_v17_cohort.py                   # all 5
    uv run python scripts/seed_crypto_v17_cohort.py --architecture tft
    uv run python scripts/seed_crypto_v17_cohort.py --dry-run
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

DOMAIN: Final[str] = "crypto"
PARENT_MODEL_ID: Final[str] = "crypto_v16b"
COHORT_VERSION: Final[str] = "v17"

# Baseline challenger name + the model_id it filters on. The
# production paper trader already tags signals with
# ``metadata["model_id"] == "crypto_v16b"`` (the canonical v16b
# production model), so registering this ChallengerSpec auto-populates
# the leaderboard from the existing decision stream — no new producer
# wiring required. Lets operators answer "does any cohort member beat
# production?" directly from a single Tournament.compute_leaderboard
# call. Plan item E11 from
# .serena/memories/_archive/plans/2026-05-18_v17-stack-comprehensive-fix-plan.md.
BASELINE_NAME: Final[str] = "crypto_v16b_baseline"
BASELINE_MODEL_ID: Final[str] = "crypto_v16b"

# (architecture-name, trainer-module-stem, one-line rationale)
# Order matches ADR-005's "5 differentiated experts" call. Names are
# the canonical model_id strings each trainer must register against
# when it produces a real artifact (e.g. tft_trainer.py → model_id
# 'crypto_tft_v17'). Keep this in sync with the trainer files'
# `register_model(...)` call sites if/when they grow one.
COHORT: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "tft",
        "tft_trainer",
        "Temporal Fusion Transformer — attention over static + time-varying covariates.",
    ),
    (
        "mamba",
        "mamba_trainer",
        "Selective state-space model — linear-time alternative to Transformer attention.",
    ),
    (
        "itransformer",
        "itransformer_trainer",
        "Inverted Transformer — attention over variates rather than over time.",
    ),
    (
        "kan",
        "kan_trainer",
        "Kolmogorov-Arnold Network — learnable activation functions on edges.",
    ),
    (
        "wavenet",
        "wavenet_trainer",
        "Dilated causal convolutions — long-receptive-field 1D conv stack.",
    ),
)


def _spec_for(architecture: str, rationale: str) -> ChallengerSpec:
    """Build the ChallengerSpec for one cohort member.

    Convention: challenger name == model_id == ``crypto_<arch>_v17``.
    Keeping the three equal removes the indirection layer between the
    tournament leaderboard (keyed by challenger name) and the model
    registry (keyed by model_id).
    """
    model_id = f"{DOMAIN}_{architecture}_{COHORT_VERSION}"
    return ChallengerSpec(
        name=model_id,
        parent_model_id=PARENT_MODEL_ID,
        model_id_filter=model_id,
        # dl_expert tag is load-bearing: auto_promote_eligible gates any
        # challenger tagged "dl_expert" behind the ADR-005 §5 preconditions
        # (≥5 diverse DL experts + settlement signal) before flipping it to
        # shadow_production. Every v17 cohort member is a deep net, so each
        # MUST carry the tag — without it the gate is silently bypassed and a
        # single crypto DL expert could graduate before the cohort is ready.
        tags=["dl_expert"],
        notes=(
            f"v17 cohort member — {rationale} "
            f"Scored only against validator-outcome rows whose model_id == "
            f"{model_id!r} (per-challenger inference, plan item #2). Will show "
            "n=0 until the matching trainer produces signals tagged with that "
            "model_id; substrate registration is intentional so the trainer "
            "and the leaderboard line up on day one."
        ),
    )


def _baseline_spec() -> ChallengerSpec:
    """Build the baseline ChallengerSpec for production-comparison.

    Filter on the production v16b model_id; the paper trader already
    tags signals with this id, so the baseline line on the leaderboard
    auto-populates from existing decisions.
    """
    return ChallengerSpec(
        name=BASELINE_NAME,
        parent_model_id=PARENT_MODEL_ID,
        model_id_filter=BASELINE_MODEL_ID,
        notes=(
            "Production baseline (crypto_v16b). Scored against the same "
            "validator-outcome rows the paper trader already produces; no "
            "separate producer wiring needed. The leaderboard answer to "
            "'does any v17 cohort member beat production?' is this line "
            "vs. the 5 architecture lines. Plan item E11."
        ),
    )


def seed_baseline(*, dry_run: bool = False) -> str:
    """Seed the production-baseline challenger. Returns one-line status."""
    spec = _baseline_spec()
    tournament = get_tournament(DOMAIN)
    if spec.name in tournament.state.challengers:
        return f"already-seeded:baseline={spec.name}"
    if dry_run:
        return f"would-seed:baseline={spec.name}@{tournament.state_path}"
    tournament.register_challenger(spec)
    return f"seeded:baseline={spec.name}@{tournament.state_path}"


def seed_architecture(architecture: str, rationale: str, *, dry_run: bool = False) -> str:
    """Seed one cohort member. Returns a one-line status string.

    Idempotent + reconciling: if the challenger is already registered but
    its ``tags`` drifted from the desired spec (e.g. it was seeded before
    the ``dl_expert`` tag was added), the tags are updated in place rather
    than skipped. This lets a re-run repair existing tournament state so
    the ADR-005 §5 gate engages, without requiring deactivate/re-register.
    """
    spec = _spec_for(architecture, rationale)
    tournament = get_tournament(DOMAIN)
    existing = tournament.state.challengers.get(spec.name)
    if existing is not None:
        if existing.get("tags") != spec.tags:
            if dry_run:
                return f"would-retag:{architecture}={spec.name} {existing.get('tags')}→{spec.tags}"
            existing["tags"] = list(spec.tags)
            tournament.state.save(tournament.state_path)
            return f"retagged:{architecture}={spec.name} tags={spec.tags}"
        return f"already-seeded:{architecture}={spec.name}"
    if dry_run:
        return f"would-seed:{architecture}={spec.name}@{tournament.state_path}"
    tournament.register_challenger(spec)
    return f"seeded:{architecture}={spec.name}@{tournament.state_path}"


def seed_all(
    architectures: list[str], *, dry_run: bool = False, include_baseline: bool = True
) -> list[str]:
    by_arch = {arch: (arch, rationale) for arch, _trainer, rationale in COHORT}
    results: list[str] = []
    if include_baseline:
        results.append(seed_baseline(dry_run=dry_run))
    for arch in architectures:
        if arch not in by_arch:
            results.append(f"skip:{arch}=unknown_architecture")
            continue
        results.append(seed_architecture(arch, by_arch[arch][1], dry_run=dry_run))
    return results


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--architecture",
        action="append",
        choices=[a for a, _t, _r in COHORT],
        help="Limit to one architecture (repeatable). Default: all 5.",
    )
    p.add_argument("--dry-run", action="store_true", help="Report what would happen; no writes.")
    p.add_argument(
        "--no-baseline",
        action="store_true",
        help=(
            "Skip seeding the production-baseline challenger "
            f"({BASELINE_NAME!s} filtering on model_id={BASELINE_MODEL_ID!r}). "
            "Default seeds it so 'beats production?' is answerable on day one."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit one JSON summary line as the final stdout line (routine consumption).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    architectures = args.architecture if args.architecture else [a for a, _t, _r in COHORT]
    results = seed_all(architectures, dry_run=args.dry_run, include_baseline=not args.no_baseline)
    for r in results:
        print(r)

    if args.json:
        print(
            json.dumps(
                {
                    "dry_run": args.dry_run,
                    "architectures": architectures,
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
