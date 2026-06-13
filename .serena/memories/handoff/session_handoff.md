# Session Handoff — v1.0.0 GA-cut prep + doc-sync + PR-backlog triage (2026-06-07 → 2026-06-12)

> ⚠ This file was twice reverted to a stale 2026-06-04 baseline by a parallel
> dashboard-audit session sharing `.serena/` (a `git checkout`/commit there clobbers
> uncommitted memory writes). Rewritten 2026-06-12. If it reverts again, the durable
> record is the home auto-memory index (`~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`)
> + `docs/SESSION_LOG.md` 2026-06-10 entry.

## TL;DR
Drove Sibyl to the **v1.0.0 GA cut line** (ADR-006, target **Mon 2026-06-15**). **11/12
mechanical gates PASS; C5 (30-day soak) is the only open gate — pure calendar, matures
~6/15.** Built the release scorecard, closed C3, hardened the freeze, durably fixed gmk
drift, ran two `/sync` passes, and triaged the PR backlog under freeze discipline.

## GA gate state (verified live on gmk)
- **C1** WARN-by-design (`0.4.x-dev`; release.sh bumps to 1.0.0 at the cut)
- **C2/C3** ✅ closed (#820 ledger; P1-5 env split #817)
- **C4** ✅ halt-free streak 7/7 (recon-latch root cause #668+#806)
- **C5** ⏳ ONLY open gate — calendar, ~6/15
- **C6–C12** ✅ PASS (C10 OpenAPI 117=117; C12: halts=0, 7 risk gates clear, shadow=`equities_v8_use_meta_features`)
- Measuring stick: **`just release-check`** (`scripts/verify_release_criteria.sh`).
- **Cut is landmine-free** (verified): `release.sh v1.0.0` sound — one `[Unreleased]`, zero pre-existing `[1.0.0]`, notes-extraction OK, signing config present. Sole operator step: `git pull --ff-only origin main` before running it. Post-cut: `pyproject → 1.1.0-dev`, ADR-006 Accepted→Met.

## Shipped this session (merged to origin/main)
- **Release machinery:** #816 scorecard + just recipe; #827 two-layer portal auth + C12 fixes; **#831** ultra-review hardening (8 false-PASS classes closed).
- **C3 / env split:** #817 `/etc/sibyl/env.backup-only` (closes the 2026-05-13 102-unit outage class); #820 postmortem ledger.
- **CHANGELOG/soak:** #819 `[Unreleased]` backfill + release.sh collision fix; #818 v8c soak metric provenance.
- **/loop TODO reconciliation:** #833 (AD-1..20), #834 (P2-D tests), #836 (C-criteria), #837 (LV-2 xlang parity).
- **Autodev freeze knob:** #846 `SIBYL_AUTODEV_REQUEST_MERGE_APPROVAL=0` (PRs opened, no merge nudge).
- **Settlement hardening:** #847 flock both shared sinks + pipe-safe `_normalize_key`.
- **gmk drift fix (durable):** #856 gitignored runtime-state + removed `equities_v8b`; #857 skip-worktree bootstrap + autopilot-retrain exit-127 fix. See `mem:reference_gmk_git_runtime_state_architecture`.
- **Sentry:** #814 activated on gmk (`sentry_initialized environment=gmk-prod`).
- **/sync pass 1 (#859):** SESSION_LOG 2026-06-10 GA-cut entry + CLAUDE.md/SESSION_LOG stats refresh.
- **/sync pass 2 (#893):** drift fixes — CLAUDE.md (+`exchanges/bybit/`, 5 Module Map rows compat/orchestration/pricing/push/tracking, deploy 398→407, README list 20→~49), README/deploy unit counts→407, scripts/README (+verify_release_criteria.sh +git_skip_worktree_seeds.sh), KEY_CLASSES (+observability.py Sentry, +settlement_outcome_projector), TODOS reconciliation.

## PR-backlog triage (freeze discipline; user owns autodev/dashboard PRs)
- **Merged #865** — sports-dashboard display fix (drops fake +4900% EV, stale-LIVE games; audit findings #6/7/8). Freeze-safe.
- **Closed #881/#882/#889** — stale `[needs-human]` recon-escalation investigation docs (their merge-maps already executed: #861/#862/#863/#867/#868 merged).
- **Backlog drained further by parallel session 6/12:** **#905** (OCaml engine extension — Incremental live-risk, futures term-structure, perp risk+gates, pricing invariants; 23 files) MERGED; **#854** (killswitch-investigator dedup) CLOSED; #902/#903/#904 (supervisor/digest/freshness OPS fixes) merged.
- **Still OPEN:** **#866** (NEW live risk gate Layer 4c, crypto bracket-leg cap — trading-path, **held post-cut**, resets C5 if merged); **#906** (architect test de-flake — freeze-safe, ready).

## Open / next
- **Mon 6/15 = the cut.** Two GA-cut crons armed + verified: Sat 6/13 09:07 ET gate check, Mon 6/15 08:37 ET GO/NO-GO preflight.
- **Post-cut merges:** #866 (risk gate), and #906 if not already landed.
- **Parked Serena hygiene (collision-blocked):** `plans/_index.md` backfill (8 May plans) + remove 2 landed `.claude/handoff/` dirs (2026-05-10, 2026-05-17) — waiting on the parallel session to release the shared store.
- **3 system-scope trainer failures** (sibyl-train/retrain-mlb/retrain-nhl, $HOME-unset PATH-127) — fix in autodev branch, no C5 impact.

## Key references
- `mem:reference_gmk_git_runtime_state_architecture` · `mem:core/project_overview`
- ADR-006 `docs/adr/006-v1.0-ga-readiness.md`; runbook `docs/runbooks/v1.0-release.md`
- `docs/SESSION_LOG.md` 2026-06-10 entry; `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`
