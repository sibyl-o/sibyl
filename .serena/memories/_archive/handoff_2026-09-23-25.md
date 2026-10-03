# Session handoff — 2026-09-23/25

(The prior 2026-09-21/22 handoff was archived to `_archive/handoff_2026-09-21-22.md`, not deleted.)

## Where things stand

- `main` = `516b700c5` (#2344). 25 PRs merged 09-23 → 09-25; 12 of them on 09-25.
- gmk is still at `86742bab7` and alembic 070. The operator's deploy runbook is `.claude/handoff/2026-09-24/deploy_2326_runbook.md`. Its order:
  1. migrate FIRST (071), from a `git archive` export;
  2. pull;
  3. run `deploy-local.sh`;
  4. REMOVE the weather family drop-in (registration is held);
  5. q10 capture (read-only);
  6. #2325 remediation;
  7. seed the weather baseline before Mon 02:31 EDT.

## Operating model (from 09-25)

- **tau is PM** and dispatches to two dev sessions, **sibyl-0c** and **sibyl-e2**.
- The PM does not author critical-path PRs.
- Every PR gets a 7-leg panel. Proposed survivors are RUN in private detached worktrees.
- Merge only after a round with no [CODE] finding and green CI, with `PANEL-VERDICT` posted in its own call before `safe-merge`.
- One CI push at a time.
- Before any push, run whole-tree mypy and `gen_module_map --check`. The Mac's `just pre-push` is always red and hides both.

## Next, in order

1. **#2345** (weather HELD positions never settle; blocks the RSI evidence floor). The fix is parked on `claude/held-capture-2026-09-25` @ `c439390c6`. Panel it, then open the PR.
2. **Family prune-exemption PR** (0c). The spec is DESIGN §5 D7. Registration stays held until it deploys.
3. **RSI PR-3b** per `.claude/handoff/2026-09-25/rsi-pr3b/DESIGN.md` rev 3. Operator decisions are in `.claude/handoff/2026-09-24/rsi_pr3b_operator_decisions.md`.
4. **#2338** (cohort daemons), on `claude/nfl-cohort-loop-2026-09-25` @ `a62c5cede`. Round-1 folds per `adjudication_2338_r1.md`, then a rebase that drops and regenerates the module-map commit.
5. **pconv PR-2b**, after the operator's 071 migrate and q10 capture. Pick ONE builder.

## What the arc found (not process)

- The base DSR is **vacuous** on 1−Brier: the identity θ scores 0.953.
- `mean_ic ≥ bar + 0.02` is **unpaired**: an easier week reads as edge.
- So PR-3b's paired, K-corrected LB is the only real guard.
- Pruning retires family θ **permanently**, on the very criteria PR-3b rules out, so the family is exempt (operator, 7/7).
- Same-date events are uncorrelated; the dependence is by CITY. The event bootstrap stands.
- #2345: since #2313, a held position waits for a venue verdict that the capture never requests.
- #2346: the ensemble book never sweeps (its `weather_ensemble` stem).
- #2347: `end-claude-session.sh` re-creates squash-merged branches, so don't use it on merged ones.

## Hygiene state (09-25 close-out)

- Worktrees 182 → 33; the remainder is dirty, has an open PR, or holds pushed/unpushed work.
- Local branches 274 → 95.
- 34 Codex/audit draft PRs closed (branches kept).
- 16 older `claude/*` PRs await triage.
- The primary checkout is 13 days behind (HEAD `233af9fd9`) and still carries the stranded edits of an old /sync. Those edits landed via the 09-25 /sync PR. The operator should pull or reset it: the main checkout is git-read-only for sessions.
