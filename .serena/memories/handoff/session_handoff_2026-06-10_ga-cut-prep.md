# Session Handoff — v1.0.0 GA-cut prep (2026-06-07 → 2026-06-10)

## TL;DR
Drove Sibyl to the **v1.0.0 GA cut line** (ADR-006, target **Mon 2026-06-15**). The 12
mechanical C-criteria are **11/12 PASS; C5 the only open gate** (pure 30-day soak calendar —
v0.4.0 tagged 2026-05-16, matures 6/15). Built the release scorecard, closed C3, hardened the
freeze, and durably fixed gmk's recurring working-tree drift. Soft merge-freeze held (only GA
work + #814 Sentry).

## GA gate state (verified LIVE on gmk)
- **C1** WARN-by-design (`0.4.x-dev`; release.sh satisfies at cut)
- **C2/C3** ✅ closed (#820 ledger; P1-5 env split shipped #817)
- **C4** ✅ halt-free streak (7/7); recon-latch root cause = #668+#806
- **C5** ⏳ ONLY open gate — calendar, matures ~6/15
- **C6–C12** ✅ PASS (C10 OpenAPI 117=117; C12 evidence: halts=0, 7 risk gates clear,
  shadow=`equities_v8_use_meta_features`)
- Measuring stick: **`just release-check`** (`scripts/verify_release_criteria.sh`) — PASS/FAIL/
  WARN/SKIP scorecard, gmk halves ssh-wrapped (SKIP-not-fake-PASS).

## What shipped this session (all merged to origin/main)
- **Release machinery:** #816 scorecard + just recipe; #827 two-layer portal auth (Bearer +
  X-API-Key) + PG-registry/rich-truncation C12 fixes; **#831** ultra-review hardening (8
  false-PASS classes in the scorecard itself closed — dead AND-filters, missing-file vacuous
  pass, PRs-counted-as-issues, stale origin/main, rich screen-scrape).
- **C3 / env split:** #817 `/etc/sibyl/env.backup-only` (0600 root:root, sync-on-backup mirror,
  borg `--exclude` runtime env) — closes the 2026-05-13 102-unit outage class; #820 postmortem
  P0/P1 ledger closure.
- **CHANGELOG/soak:** #819 `[Unreleased]` backfill + release.sh duplicate-heading collision fix;
  #818 `metric` provenance on v8c soak (never average raw+adjusted IC scales).
- **/loop TODO reconciliation:** #833 (AD-1..20 batch verified shipped), #834 (P2-D postmortem
  test coverage — #806 trigger_reason round-trip + timer-parse), #836 (C-criteria reconcile),
  #837 (LV-2 xlang parity already shipped #512/#514).
- **Autodev freeze discipline:** #846 `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0` — PRs opened,
  no merge nudge (queue-for-review). Dispatch loop is already PR-only; #832/#835/#838 were
  `raold`-confirmed via chatops, not autonomous. Activated on gmk.
- **Settlement hardening:** #847 flock BOTH shared sinks (`settlements.jsonl` +
  `validator_outcomes.jsonl`) vs >PIPE_BUF interleave; pipe-safe `_normalize_key`. Adversarial
  self-review caught an incomplete fix (1 of 2 sinks) + a vacuous test.
- **gmk drift fix (durable):** #856 gitignored the runtime-state set + removed deprecated
  `equities_v8b`; #857 idempotent skip-worktree bootstrap (`scripts/git_skip_worktree_seeds.sh`
  + deploy-local Step 2.6) so re-clones self-heal + fixed `sibyl-autopilot-retrain` exit 127
  (absolute venv binary). See `reference_gmk_git_runtime_state_architecture` mem.

## gmk ops done
- **Sentry activated** (#814 — DSN in /etc/sibyl/env + `uv sync --extra prod`,
  `sentry_initialized environment=gmk-prod`).
- gmk reconciled **49 dirty → 2** (the 2 = deliberately-untracked: `models/crypto_tft_v17/` +
  `docs/decisions/*.md`).
- `tournament-materialize` fixed (stale root-owned `/tmp/sibyl-tournament` → sudo rm + reset-failed).
- Dashboard failed-batch-jobs **5→3**.
- Crons armed: Sat 6/13 09:07 ET gate check; Mon 6/15 08:37 ET GO/NO-GO preflight.

## Open / next (post-freeze unless noted)
- **Mon 6/15 = the cut:** operator runs `scripts/release.sh v1.0.0` (clean tree, on main,
  Yubikey) after preflight GO; then pyproject→`1.0.1-dev`, ADR-006 status Accepted→Met.
- **3 failing trainers** (sibyl-train, retrain-mlb, retrain-nhl) — likely
  `retrain_sports_weekly.sh` season-config abort; flagged, NOT yet fixed.
- 1.1 follow-up: re-pin v8c `MIN_PROMOTE_IC` floor ~0.05 once ≥8 adjusted rounds exist.
- Commit decision pending on the 2 untracked gmk artifacts above.

## Key references
- `mem:reference_gmk_git_runtime_state_architecture` (the durable gmk-stays-clean design)
- ADR-006 `docs/adr/006-v1.0-ga-readiness.md`; runbook `docs/runbooks/v1.0-release.md`
- `docs/SESSION_LOG.md` 2026-06-10 entry; `~/.claude/.../memory/project_ga_v1_cut_2026-06-09.md`
