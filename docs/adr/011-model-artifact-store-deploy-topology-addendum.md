# ADR-011 Addendum: Skip-Worktree for Runtime-Mutated Model Artifacts

**Date:** 2026-06-16
**Status:** Accepted — implementation pending
**Builds on:** ADR-011 (registry → PostgreSQL; git-transport for committed model
baselines; borg for durability), PR #856/#857 (the `git_skip_worktree_seeds.sh`
tournament-seed pattern), `models/CLEANUP_POLICY.md`, `scripts/_claude_frozen_model_guard.sh`.
**Scope:** the *model artifact files* under `models/` — the one class of runtime-mutated
state ADR-011 left git-tracked.

## Context

ADR-011 fixed `registry.json` churn (PostgreSQL is now the registry source of truth; the
JSON file is gitignored + regenerated). It deliberately **kept the committed model
baselines in git** as the deploy transport, and rejected an object store because borg
already provides durability.

But the model **artifact files inside those tracked dirs** are still mutated at runtime on
the `gmk` prod checkout, so the working tree still goes dirty — the same drift class
ADR-011 set out to end, one layer down. Verified on `gmk` (2026-06-16):

- **`M models/nhl_v1/*`** (8 files: `win_prob_model.json`, `beta_cal.json`, `metadata.json`,
  …). The sports retrain loops overwrite the **tracked production dir in place**. (Equities
  already writes timestamped, gitignored dirs and is clean.)
- **`D models/equities_v8c/*`** (5 files). `cleanup_models._archive_one`
  (`scripts/cleanup_models.py`) does a bare `shutil.move(src, models/_archive/…)` of a
  **tracked** dir — git sees the originals deleted.

Consequence: a plain `git pull` on `gmk` fights the dirty tree, and reverting the dirty
`models/` would risk overwriting live (locally-retrained) model weights. This is why the
2026-06-16 `/api/trading` dashboard fix had to be deployed **surgically** (per-file
overwrite + restart) instead of a clean `git pull`.

Two facts constrain the fix (both verified in code):

1. **Files must exist on disk to trade.** The PG registry stores metadata only (no bytes);
   the live-order path loads weights from `config.model_dir` on disk. Gitignoring a model
   file ≠ deleting it, but a **fresh box** that hydrates via `git pull` would lack any
   untracked file — so committed baselines must stay tracked.
2. **Some "derived" files are inference inputs.** `crypto/model.py` reads
   `feature_importance.json` (:419) and `conformal.json` (:568) at predict time. Only
   `metrics.json` is purely registry/PG-bound and safe to untrack.

## Decision

Extend the **skip-worktree seed pattern** (#857) from tournament seeds to model artifacts.
Tracked model dirs become **read-only baselines** (fresh-box transport + reproducibility);
every runtime mutation of a tracked model file is hidden from git via
`git update-index --skip-worktree`. This is one consistent mechanism for all runtime model
mutation, and stays entirely within ADR-011 (git-transport for baselines, PG for metadata,
borg for durability) — **no live model is pushed out of git, no new deploy transport.**

Two alternatives within this scope were rejected — the second by the 2026-06-16 dry-run:

- **Rewrite retrain to emit versioned dirs + repoint config.** More invasive, and it makes
  the live production model gitignored, sliding toward the out-of-git topology ADR-011
  declined.
- **A maintained list of production dirs to skip-worktree** (sourced from the frozen-model
  guard's `PROD_DIRS`). The dry-run showed it would skip-worktree **57** files across 8 dirs
  when only **13** were actually mutated — needlessly freezing clean *frozen* dirs (and
  risking a hidden future dev-committed model update). It also reintroduces the exact
  recurrence gap: a forgotten list entry.

So the mechanism is **listless**: skip-worktree exactly the tracked model files git currently
reports as modified/deleted. It touches only what retrain/cleanup actually mutated, never the
frozen dirs, and auto-covers any newly-promoted in-place model with no list to maintain.

### Changes

1. **Listless skip-worktree on every deploy.** `scripts/git_skip_worktree_seeds.sh` (already
   wired into `scripts/deploy-local.sh`, re-asserted each deploy + fresh clone) gains a step
   that skip-worktrees every tracked model file git currently sees as modified/deleted
   (`git ls-files -m -- models/`; `-m` already includes deletions). Idempotent.

2. **Cleanup archives prod-safely.** `cleanup_models._archive_one` *and* `_delete_one`
   skip-worktree the dir's tracked files (`_skip_worktree_tracked`) *before* the
   `shutil.move` / `rmtree`, so archiving or deleting a tracked dir leaves no `D` at the
   moment it happens (not only at the next deploy). Fail-soft; prod never commits; the
   registry path update continues to go to PG.

3. **One-time `gmk` reconcile.** `scripts/reconcile_gmk_model_tree.sh` (dry-run default,
   `--apply` to act) skip-worktrees the currently-mutated model files to clean the existing
   tree, and *reports* (never touches) non-model noise (`uv.lock`, untracked `data/`).

Dropped from the first draft (made unnecessary by going listless): untracking
`metrics.json`, and a drift-guard test asserting a dir list — there is no list to drift.

## Consequences

- **`git pull` on `gmk` stays clean** through retrain + cleanup cycles; future deploys are a
  normal `git pull` + restart, not a surgical per-file copy.
- **Tracked baselines may lag the live retrained weights** on `gmk` (skip-worktree hides the
  local newer version) — intentional, and already true for tournament seeds. Dev reconciles
  via the existing `scripts/sync_from_gmk.sh` rsync channel. Because we never *commit* new
  versions of these dirs, a `git pull` never tries to overwrite a skip-worktree'd file (no
  pull conflict), and the frozen dirs are never touched, so a real dev-committed model update
  still applies cleanly.
- **Transient dirt between deploys** is possible: a retrain `M` stays visible until the next
  `git_skip_worktree_seeds.sh` run (deploy start, before the pull); cleanup hides its `D`
  immediately. Pulls succeed regardless — upstream never changes these paths.
- **Non-goals:** no object store, no git-LFS, no change to which model trades, no
  out-of-git transport for baselines, no maintained dir list. Option C (models fully out of
  git) is explicitly not taken here.

## Implementation checklist

- [x] `git_skip_worktree_seeds.sh`: listless skip-worktree of modified/deleted tracked model
      files (`git ls-files -m -- models/`).
- [x] `cleanup_models`: `_skip_worktree_tracked` helper wired into `_archive_one` +
      `_delete_one` before removal (+ unit tests).
- [x] One-time idempotent `gmk` reconcile script (`reconcile_gmk_model_tree.sh`).
- [ ] Update `.gitignore` "gmk drift" rationale block + `models/CLEANUP_POLICY.md`.
