#!/usr/bin/env bash
# Mark the committed-but-runtime-mutated tournament-state seeds as
# `skip-worktree` on this clone.
#
# Why: data/research/tournament_state_<domain>.json are committed SEEDS (they
# register cohort-baseline challengers; guarded by
# tests/unit/research/test_nfl_bayesian_cohort_seed.py) AND the flywheel
# rewrites them in place at runtime. Left alone, those in-place writes leave the
# production checkout perpetually dirty, which blocks the deploy-path `git pull`
# (the "gmk drift" class). `git update-index --skip-worktree` tells git to
# ignore local modifications to a tracked file — so the seeds stay committed
# (CI/fresh-clone still get them) but the runtime's rewrites never dirty the
# tree.
#
# The skip-worktree bit is PER-CLONE and NOT committed, so a fresh clone /
# disaster-recovery re-clone loses it. This script makes re-asserting it a
# one-liner; it is wired into scripts/deploy-local.sh so every deploy restores
# it, and should be run once on any new prod clone. Idempotent — re-running is a
# no-op.
#
# See .gitignore (the tournament_state block) for the architecture rationale.
set -uo pipefail

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)" || exit 0

SEEDS=(
    data/research/tournament_state_economics.json
    data/research/tournament_state_mlb.json
    data/research/tournament_state_nfl.json
    data/research/tournament_state_nhl.json
    data/research/tournament_state_weather.json
)

set_count=0
for f in "${SEEDS[@]}"; do
    # Only act on files git actually tracks — never force-create the bit on a
    # path that isn't committed (e.g. a future-renamed seed).
    if git ls-files --error-unmatch "$f" >/dev/null 2>&1; then
        if git update-index --skip-worktree "$f" 2>/dev/null; then
            set_count=$((set_count + 1))
        fi
    fi
done
echo "git_skip_worktree_seeds: skip-worktree set on ${set_count}/${#SEEDS[@]} tournament-state seeds"

# ── ADR-011 addendum: runtime-mutated model artifacts ──────────────────────
# Sports retrain overwrites tracked production dirs IN PLACE (e.g. models/nhl_v1/*)
# and cleanup_models archives tracked deprecated dirs — both dirty the prod tree
# and fight the deploy-path `git pull`, the same drift class this script already
# handles for tournament seeds. LISTLESS: skip-worktree exactly the tracked model
# files git currently sees as modified/deleted (`ls-files -m` already includes
# deletions). This touches ONLY what retrain/cleanup actually mutated — never the
# frozen dirs — and auto-covers any newly-promoted in-place model with no list to
# maintain. Idempotent. See docs/adr/011-…-addendum.md.
model_count=0
while IFS= read -r f; do
    [[ -z "$f" ]] && continue
    if git update-index --skip-worktree -- "$f" 2>/dev/null; then
        model_count=$((model_count + 1))
    fi
done < <(git ls-files -m -- models/ 2>/dev/null)
echo "git_skip_worktree_seeds: skip-worktree set on ${model_count} runtime-mutated model file(s)"
