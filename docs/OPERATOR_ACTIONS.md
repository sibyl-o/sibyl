# CI/CD Audit (2026-05-29) — Operator Actions & Dispositions

Closeout for the CI/CD pipeline audit. Most fixes are code/config that take
effect automatically once this branch merges. This file lists (1) the few
things needing manual action on gmk, (2) findings consciously left as-is
with rationale, and (3) what was already in place.

## 1. Manual actions on gmk (after merge)

| Action | Why | Command |
|---|---|---|
| Verify the deploy reframe | Confirm prod really runs from `/home/sibyl/sibyl` (DEP-1) and the `/opt` pipeline is dormant | `ssh gmk; readlink /opt/sibyl/current 2>/dev/null; systemctl --user cat sibyl-paper-crypto \| grep WorkingDirectory` |
| (Optional) delete the dead `/opt` pipeline | Once confirmed dormant, remove `deploy/post-receive` + `deploy/rollback.sh` + `/opt/sibyl` | operator decision — kept for now (fixed + DEPRECATED-headered, not a landmine) |
| First nightly cache-GC | `cache-gc` job runs automatically at 08:30 UTC; to reclaim the ~10GB now: | `GITHUB_REPOSITORY=sibyl-o/sibyl scripts/gh_cache_gc.sh --apply` |
| Bandit SAST | No action. 7 false-positive rule classes are skipped in `[tool.bandit]` (pyproject); bandit gates all other medium+ rules. (Switched off the flaky `-b` baseline mid-PR — see below.) |

Everything else (alembic-on-deploy, CI-green gate, fork-gating, SAST gate,
dependabot grouping, pip-audit gate, healthcheck) activates on merge with no
manual step. `deploy-local.sh` now migrates + healthchecks on the next deploy.

## 2. Already in place (audit hypotheses that were already covered)

- **CPU isolation / concurrency cap** (critic): `deploy/systemd-user/sibyl-ci.slice`
  already exists (CPUQuota=600%, MemoryMax=24G) and **all 8 gh-runner units
  already set `Slice=sibyl-ci.slice`** — CI cannot starve the trader. No action.
- **Runner `_work` cleanup**: `runner_work_cleanup.sh` + timer already prune
  stale work trees; this audit *extended* it to also `uv cache prune` + clear
  opam scratch (reuses the same timer).
- **Orphan auto-fix process**: now bounded by `timeout` in `ci_fail_dispatch.py`
  (`SIBYL_CI_FIXER_TIMEOUT`, default 30m).

## 3. Consciously NOT changed (accepted / out-of-scope), with rationale

| Finding | Disposition |
|---|---|
| **Critic SPOF** — CI co-located with prod on one host | Accepted risk for a single-operator home rig. Partial mitigations in place: `sibyl-ci.slice` caps CPU; workflow-lint/secret-scan/cache-gc/circuit-breaker/notify already on `ubuntu-latest`. *Future option:* move typecheck/lint/config-validate to `ubuntu-latest` too (loses warm gmk cache; weigh before doing). Not forced — it's a tradeoff, not a bug. |
| **GAP-2** — autopilot auto-promote "bypasses" candidate-backtest | **RESOLVED → by-design** (investigated 2026-05-29). Autopilot (`retrain_loop.py`) never commits/pushes — it mutates `models/registry.json` in place after running its OWN walk-forward + canary + overfitting gate (the same `promotion_gate.decide()` the CI uses), and only promotes to `shadow_production` autonomously per ADR-005 §4. The autonomous main commits come from retrain wrappers (`scripts/retrain_*.sh`) that register `status=experimental` candidates behind their own IC-ratio gate. So the autonomous path is independently gated; the CI candidate-backtest gate covers the *operator-PR* path. Forcing autopilot through a PR would *break* ADR-005 autonomy and duplicate the gate. No change. |
| **COR-9** — squash-merge sha never integration-tested | **DONE 2026-05-29.** Extracted ci.yml's integration job into a reusable workflow (`.github/workflows/integration.yml`, `workflow_call`); ci.yml calls it on PR (fork-gated, `[skip-int]`) and nightly.yml calls it on schedule → tests main's tip off-hours, closing the squash-merge gap with zero duplication. Nightly integration is non-paging (notify-red fires on CI/Test only), so the intermittent R flake is tolerable there. Result surfaced in the nightly sticky-issue report. |
| **Runner R-install (intermittent, infra)** | `r-lib/actions/setup-r@v2` intermittently fails on the gmk pool: `Failed to install R: sudo exit 100` (~33% of recent runs — transient apt contention when concurrent integration jobs hit apt, NOT a missing version). **Mitigated 2026-05-29** with a one-shot retry in ci.yml (first attempt non-fatal, second clears the transient lock). Durable fix is still operator-side: refresh the runner CRAN apt source, or configure setup-r to use gmk's system R with a user-writable lib. |
| **GAP-9** — Dockerfile/compose image unused in prod, unscanned | Prod is bare-metal systemd; the image is dev/optional. Entrypoint multi-head bug fixed (critic). Not worth a CI build+scan job for an unused artifact; documented here instead. |
| **DRY-5 / PERF-6** — CI & Test are two workflows with identical triggers | Harmless split (different job buckets). Merging risks churn for no functional gain; the workflow-name coupling is mitigated by documentation in `docs/CI_GATES.md`. |
| **DRY-9** — workflows are >50% comments | The comments are load-bearing institutional history (cache-key bug class, opam yank saga). Style preference, not a defect. |
| **PERF-7** — candidate-backtest's `dev-prod` venv flavor | Deliberate — it needs the full prod model surface to run real backtests. The `setup-sibyl-venv` composite now owns it cleanly. |
| **COR-10** — clean-runner-tmp truncates `$GITHUB_ENV` | Addressed indirectly: every job now re-establishes its env via the `setup-sibyl-venv` composite. No standalone change needed. |
| **COR-12** — `alembic upgrade heads` applies all branch tips | Working as designed; the multi-head tree is intentional. The destructive-migration lint already guards the dangerous ops. |
| **COR-13** — expired deselect TTL reds unrelated PRs | Working as designed — an expired TTL *should* force re-audit. That's the gate's purpose. |
| **DEP-10** — `check-deploy-extras.sh` marker map can miss renamed extras | Inherently heuristic; a stricter check would add false-positive noise for a low-value drift detector. Left as best-effort. |
| **DEP-13** — `uv sync --frozen` stale venv on rollback | Moot for the live path: `deploy-local.sh` rollback uses `git reset --hard` + a fresh `uv sync` (not `--frozen`), so the venv re-resolves against the rolled-back lock. Only affected the dead `/opt` pipeline. |

## 4. Refuted during verification (no action — listed for the record)
SEC-10, PERF-2 (pyproject in cache key is load-bearing for dependabot bumps),
PERF-4 (enable-cache is complementary, not redundant), PERF-5, DEP-11
(prune-vs-rollback race can't occur), HYG-1 (default shell already has
pipefail), HYG-12 (fixer is fire-and-detach, not blocking).
