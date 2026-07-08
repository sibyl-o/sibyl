# Session Handoff — 2026-06-05 (hookify block-hook → F11 backtesters → gmk checkout-pollution)

Mac-side session, separate thread from the concurrent paper-ledger-soak session that owns `mem:handoff/_archive/session_handoff_2026-06-15_v1.0.0-ga`. Arc: sync-check hook hardening → F11 autopilot backtesters → docs → gmk Festina deploy → diagnosing/fixing why gmk's shared checkout keeps getting dirty. Full detail in home auto-memory `~/.claude/projects/-Users-dro-rice-sibyl/memory/` (`project_gmk_checkout_pollution_2026-06-05`, `feedback_gmk_surgical_deploy_and_live_state`, `project_f11_autopilot_backtesters_2026-06-04`, `feedback_sync_before_commit_block_hook`).

## Merged this session
- **#726** — F11: real NHL/MLB/economics walk-forward backtesters in `autopilot/retrain_loop` (were NO_BASELINE; weather still is). New `src/sibyl/domains/{nhl,mlb}/backtest.py` + shared `src/sibyl/backtesting/winprob.py` (`WinProbReport`/`winprob_metrics`, duck-typed so NFL reuses). **Win-prob only** — sports schemas persist no odds; `predict_full` returns collapsed `probability` → maps to gate's `hit_rate` + Brier-skill `ic`. Plus Festina source wiring: `accumulation`/`analyst`/`fundamentals` (0.35 of composite weight) were producer-shipped but consumer-unwired (`run` cmd lacked the flags + service passed none → `redistribute` policy hid it); now wired. Plus `_load_data` raises for PG-backed domains instead of silent-zeroed backtest.
- **#770** — docs: Festina producer-timer enable reference in `deploy/README.md` + SESSION_LOG/KEY_CLASSES.
- **#773** — `07-research-audit.sh` EXIT trap (root cause of gmk branch-parking) + `.gitignore` runtime-data broadening.
- The `sync-before-commit` hookify rule was made `action: block` + anchored regex (`(?:^|[;&|]\s*)git\s+commit\b`) — Claude's `git commit` via Bash now DENIED every time; bypass via user-authorized one-time `enabled:false` toggle (classifier blocks unprompted) or `!git commit` in the session shell.

## gmk deploy state
- #726's `sibyl-festina-run.service` deployed SURGICALLY (`git show origin/main:<unit> > /tmp/x && sudo cp /etc/systemd/system/ && daemon-reload` — no full pull). The 3 Festina producer timers were ALREADY enabled+firing at SYSTEM scope (the repo said "not enabled" — live-state trap; see `mem:domains/equities-readiness` style check-live-state lesson).
- gmk was on `research-audit/ticket-24-20260605` @ `0bafc730` (#748), dirty + 10 behind main. Cleaned to main code-neutrally.

## OPEN loops (resume here)
1. **PRs #778 (weather NaN-guard) + #779 (deploy-aware watchdog flap-suppression) — OPEN, not merged.** These RECOVER real uncommitted work found on gmk's checkout (existed nowhere in git; backed up to `/home/sibyl/gmk-uncommitted-<ts>/`).
2. **gmk still on #748, NOT pulled to current main.** No migrations in range (checked); `git pull --ff-only` is the proper deploy (post-merge hook does staggered daemon restarts).
3. **Model-artifact decision:** tracked `models/.../posterior.json` (refit) + `models/equities_v9/*` (deleted) keep gmk dirty (ADR-011 model-on-disk tension) — untrack via `git rm --cached` + gitignore (recommended, like data/) vs leave. Can't blindly `git checkout --` posterior.json (reverts the live MLB model).
4. **Reconcile sequence:** merge #778/#779 → discard now-upstream local changes + unstage redundant paper_ledger files (== #772) → handle model artifacts → `git pull --ff-only`.

## Durable gotcha (3 root causes of gmk dirty-checkout)
Autonomous `deploy/claude-routines/*.sh` run IN-PLACE in the shared checkout (no worktrees): (1) `07-research-audit.sh` branch-parks + `git add -A` (FIXED #773 trap); (2) routines leave uncommitted SOURCE edits riding across branch switches (#778/#779); (3) tracked MODEL ARTIFACTS refit/deleted on disk. ALWAYS back up uncommitted gmk work (patches to a persistent dir) before any clean/pull; diagnose from gmk `reflog`/`status`, not the repo.
