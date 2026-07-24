#!/usr/bin/env bash
# delete_stale_branches.sh — cleanup script for sibyl-o/sibyl
#
# Generated 2026-05-10 by the branch-cleanup session.
# Deletes 42 remote branches whose content is on main (or superseded).
# Run from any machine with normal push permissions to origin.
#
# Safe to re-run — `git push --delete` is idempotent (errors on already-gone
# branches but doesn't break the script with `set +e`).

set +e
echo "=== Deleting 42 stale remote branches on sibyl-o/sibyl ==="

# ---------------------------------------------------------------------------
# Group A: PR head branches whose PRs merged this session
# ---------------------------------------------------------------------------
git push origin --delete docs/economics-zombie-audit              # PR #10 merged
git push origin --delete docs/strategic-synthesis-2026-05-09      # PR #11 merged
git push origin --delete docs/ibkr-options-ledger-gap             # PR #13 merged
git push origin --delete docs/session-closeout-2026-05-10         # PR #26 merged

# ---------------------------------------------------------------------------
# Group B: Original PR branches replaced by session resubmits
# ---------------------------------------------------------------------------
git push origin --delete feat/pnl-routines-18-19                  # PR #8 → resubmit #41 merged
git push origin --delete feat/routine-21-settlement-stream-health # PR #34 → resubmit #42 merged
git push origin --delete feat/equities-dl-experts-trainers        # PR #35 → combined #43 merged
git push origin --delete feat/equities-dl-stacker                 # PR #36 → combined #43 merged
git push origin --delete feat/equities-dl-orchestrator-v8h        # PR #37 → combined #43 merged
git push origin --delete feat/equities-v7-panel-dump              # PR #38 → combined #43 merged
git push origin --delete feat/equities-feature-sequence-plumbing  # PR #39 → combined #43 merged
git push origin --delete docs/runbook-deploy-dl-stacker-v8h       # PR #40 → combined #43 merged
git push origin --delete feat/futures-strategies                  # PR #5 → transplant #45 merged

# ---------------------------------------------------------------------------
# Group C: Closed-as-superseded
# ---------------------------------------------------------------------------
git push origin --delete feat/routine-21-stream-health            # PR #12 closed
git push origin --delete docs/v7-validation-status                # PR #14 closed
git push origin --delete fix/systemd-failed-services              # PR #7 closed (fixes cherry-picked via #44)
git push origin --delete flywheel-3-agents                        # PR #6 closed — content byte-identical on main

# ---------------------------------------------------------------------------
# Group D: Session intermediate branches (now redundant)
# ---------------------------------------------------------------------------
git push origin --delete claude/pnl-routines-18-19-rebased        # merged via #41
git push origin --delete claude/routine-21-settlement-stream-health-merged  # merged via #42
git push origin --delete claude/equities-dl-experts-trainers-merged         # subsumed by #43
git push origin --delete claude/dl-stack-combined                 # merged via #43
git push origin --delete claude/futures-strategies-transplant     # merged via #45
git push origin --delete claude/cleanup-git-branches-NUZ5v        # merged via #44
git push origin --delete test-push-permission-check               # one-off probe

# ---------------------------------------------------------------------------
# Group E: Orphan branches with no PR (content captured elsewhere or trivial)
# ---------------------------------------------------------------------------
git push origin --delete worktree-agent-a97bd5b28bc0d3da4         # 3 commits identical to #8 → main via #41
git push origin --delete worktree-agent-ac1f9162d98c944d3         # 1 commit identical to #13 → already on main
git push origin --delete fix/alpaca-options-domain                # PR #9 closed-unmerged; superseded by #20
git push origin --delete feat/routine-21-settlement-health        # only docs(sync) commit, already on main
git push origin --delete alpaca-options-domain-routing            # 8 commits all captured upstream
git push origin --delete doc/v7-validation-status-2026-05-10      # cherry-picked into main via #44

# ---------------------------------------------------------------------------
# Group F: Already-merged earlier PRs (pre-this-session)
# ---------------------------------------------------------------------------
git push origin --delete feat/alpaca-asset-class-propagation      # PR #20 merged
git push origin --delete feat/economics-settler-rate-cuts         # PR #17 merged
git push origin --delete feat/futures-phase0                      # PR #3 merged
git push origin --delete feat/futures-phase1                      # PR #4 merged
git push origin --delete feat/ibkr-options-ledger                 # PR #19 merged
git push origin --delete feat/v7-revalidation-pipeline            # PR #23 merged
git push origin --delete fix/ci-crypto-test-assertions            # PR #16 merged
git push origin --delete fix/ci-typecheck-and-deps                # PR #15 merged
git push origin --delete fix/festina-imports-plus-asset-class     # PR #18 merged
git push origin --delete fix/festina-stats-backfill               # PR #21 merged
git push origin --delete hotfix/multiplier-aware-pnl              # PR #2 merged
git push origin --delete claude/remote-control-FfwFc              # PR #22 merged

# ---------------------------------------------------------------------------
# Group G: Auto-emitted research-audit tickets (will re-emit if findings valid)
# ---------------------------------------------------------------------------
git push origin --delete research-audit/ticket-3-20260505
git push origin --delete research-audit/ticket-4-20260506
git push origin --delete research-audit/ticket-5-20260507
git push origin --delete research-audit/ticket-6-20260508

# ---------------------------------------------------------------------------
# Group H: 7 stale 2026-04-24 branches — VERIFIED on 2026-05-10:
#   All 7 have their key source files already on origin/main:
#     - 5 are byte-identical (SHA match): equities-v8c-soak-canary,
#       feat/t1-1-local-llm-backend, feat/t1-2-backtest-sweep-farm,
#       feat/t1-5-t3-1-festina-nightly-duckdb, wire-nightly-analytics-runners
#     - 2 have NEWER content on main:
#       feat/t2-1-prometheus-grafana (main grew 8→25 metric families, "Phase A expansion")
#       feat/overnight-batch-llm-jobs (main has minor formatting + type cleanup)
#   No work loss from deleting these.
# ---------------------------------------------------------------------------
git push origin --delete equities-v8c-soak-canary
git push origin --delete feat/overnight-batch-llm-jobs
git push origin --delete feat/t1-1-local-llm-backend
git push origin --delete feat/t1-2-backtest-sweep-farm
git push origin --delete feat/t1-5-t3-1-festina-nightly-duckdb
git push origin --delete feat/t2-1-prometheus-grafana
git push origin --delete wire-nightly-analytics-runners

echo ""
echo "=== Done. Remaining branches: ==="
git ls-remote --heads origin | awk '{print $2}' | sed 's|refs/heads/||' | sort
