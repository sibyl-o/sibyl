# Next 2 Weeks: DR-verify → Jul-20 prep → VaR timer → NFL v5 (panel-sequenced)

## Context

The v17 arc closed (self-watching timer deployed). Asked "what next," a full panel consult (6/6 legs) converged on a ranked 2-week sequence, and a code-verification pass showed several "planned" roadmap items already exist — shifting the work from *building* to *verifying/activating*:

1. **DR verification is the sleeping giant** (unanimous #1): the Aug-19 pre-registered gate's entire evidence base lives on one home server (gmk). Substantial machinery already exists (borg → TrueNAS + external-USB drills, PG restore drill with sentinel queries, `/etc/sibyl/env.backup-only` in the backup set) — the job is proving it works end-to-end and closing the true-offsite + secrets-recovery gaps.
2. **NFL v5 is the hard deadline** (promote by Aug 30, season Sep 9): start development NOW (waiting until after Aug-19 leaves ~11 days → rushed overfit model), but pre-register the sweep protocol first so iterating the pruner isn't p-hacking. NFL work does NOT touch the Aug-19 measured sleeves.
3. **Time-boxed smalls**: pre-build the two dated Jul-20 checks; wire the nightly VaR/CVaR backtest timer (module verified complete, no scheduler).
4. **Explicitly refused (panel-unanimous, pre-Aug-19)**: dark-knob activations (covariance λ, μ-shrinkage k, LLM self-consistency k), TCA refit loop (perturbs measured cost surfaces), dashboard perf leftovers, the 63-item wiring backlog, the equities PIT-leak re-ingest (measurement-validity decision → post-Aug-19).

Standing discipline throughout: worktree per PR, panel review before every merge, `just safe-merge`, gmk deploy + live verify, observe-only additions never perturb the Aug-19 measured surfaces.

---

## WS1 — DR verification (FIRST, ~1-2 days)

**Goal:** a provable, documented answer to "gmk dies tomorrow — what survives and how do I rebuild?"

**Existing assets (verified in repo):** `deploy/scripts/sibyl-backup` (pg_dump + `models/` + `data/` + `/etc/sibyl/` + systemd units; excludes tmp/scratch); borg repos: internal `ssh://borgwarehouse@truenas-scale/...` + external-USB via `BORG_DRILL_TAG=external`; drill timers `deploy/systemd/sibyl-borg-restore-drill{,-external}.{service,timer}`; `scripts/borg_restore_drill.sh` (borg check --verify-data → extract → throwaway-PG restore → sentinel queries → lessons row on pass / OPS ticket on fail, hardened in #1307); secrets: `/etc/sibyl/env.backup-only` IS archived; age keys operator-managed (NOT in backup).

**Steps:**
1. **Live audit (read-only, ssh gmk):** timer enablement + last-run results for `sibyl-borg-backup{,-external}`, `sibyl-borg-restore-drill{,-external}`, `sibyl-db-backup`; journal of the most recent drill; borg repo reachability (TrueNAS + external mount present?); freshness of `/etc/sibyl/env.backup-only` vs `/etc/sibyl/env`; confirm the backup set actually covers `data/validator_outcomes.jsonl` + the sleeve NAV/returns files feeding Aug-19 (spot-check a `borg list` of the latest archive).
2. **Fire both drills live** (`systemctl start sibyl-borg-restore-drill` then the `-external` twin) and verify sentinel PASS in the journal. If either fails → that becomes the immediate fix.
3. **Gap-close — true offsite:** TrueNAS is same-LAN (house-level event takes gmk + NAS + probably the USB drive). Present options to the operator (borgbase/rsync.net remote repo vs rotated off-premise drive protocol) — **operator decision + credentials required; I do not create accounts or move secrets.** Whatever is chosen, wire it as a third borg target unit + document.
4. **Gap-close — secrets recovery runbook:** document the from-scratch recovery path in `docs/runbooks/disaster-recovery.md` (new or extend `db-backup-restore.md`): borg passphrase custody (`/etc/sibyl/borg.env` is itself a tier — where is ITS copy?), age key custody, GitHub access, `/etc/sibyl/env` reconstruction. **Key custody steps are directed to the operator** (e.g. verify the age key + borg passphrase exist in the password manager / printed copy off-site) — I write the checklist, the operator confirms each item.
5. **Deliverable:** a DR scorecard (what's provably restorable, RPO/RTO estimates, remaining accepted risks) committed to the runbook + PR.

**Verify:** both drills PASS in journal; scorecard items each marked PROVEN / OPERATOR-CONFIRMED / ACCEPTED-RISK.

---

## WS2 — Jul-20 checkpoint prep (time-boxed ≤1 day; BEFORE Jul 20)

**Check 1 — crypto ECE re-gate recheck (n≈150):**
- Locate the pre-registered recheck procedure from the 07-09 guard arc (grep the merged `flywheel-guard-ece` PR / `docs/preregistration/`); the tooling orbit is `scripts/refit_rolling_calibrators.py` + `cohort_shadow._rolling_recal_enabled` (`SIBYL_CRYPTO_ROLLING_RECAL`, default OFF — KILL currently STANDS).
- Codify as one runnable command (script or documented invocation) that reports: current n, ECE/Brier-skill of the recal layer vs raw, and a KEEP-KILL / REVISIT verdict per the pre-registered bar. Count rows now to confirm n≈150 is actually reachable by Jul 20.

**Check 2 — ADR-025 mlb live-secondary validation (~100 settled):**
- Per ADR-025 §4: the promoted candidate must not regress **live Brier** over its first ~100-200 settled vs the incumbent's preceding same-length window, tolerance +0.01.
- Resolve the actual promoted model_id from the PG registry on gmk (`mlb_20260712` per session memory vs `mlb_honest2_20260711` per doc — verify, don't assume).
- Build a small check script over `model_performance_series` / `compute_scoreboard` (`src/sibyl/monitoring/scoreboard.py`) implementing exactly that comparison; print a PASS / REGRESSION verdict + n.
- Decision (cheap): run manually on the day vs a self-retiring timer — default to **manual-run script + calendar note** (Gemini's point: don't over-automate a one-shot), unless the check needs daily accrual monitoring.

**Verify:** both checks execute today against live gmk data (with "n not yet reached" as the expected current verdict), unit tests on the comparison logic.

---

## WS3 — VaR/CVaR nightly timer (time-boxed ~half day, observe-only)

- CLI already exists: `sibyl var-backtest --from-pnl-history` (reads `portfolio_nav_history` PG, Kupiec + Christoffersen + ES → `VarBacktestReport` verdict OK/MISCALIBRATED/INSUFFICIENT_DATA). No scheduler exists.
- Add `deploy/systemd-user/sibyl-var-backtest.{service,timer}` (nightly ~05:30 UTC, oneshot, journal + write a small `data/research/var_backtest_latest.{json,md}` artifact) following the `sibyl-v17-signal-watch` conventions (EnvironmentFile, MemoryMax, SyslogIdentifier). Possibly a thin wrapper script if the CLI lacks an artifact-output flag — reuse, don't rebuild.
- Deploy: `sync_user_units.sh` + enable + one manual run; expected first verdict likely INSUFFICIENT_DATA (30-forecast floor) — that's honest accrual, same pattern as the v17 watch.

**Verify:** live gmk run exits 0 with a verdict line in journal + artifact written; timer scheduled.

---

## WS4 — NFL v5 iteration (main work, development-only; promotion gate ~Aug)

**Goal:** a promotable v5 candidate that beats `nfl_lf4_20260711` (acc 0.636 / AUC 0.678) through the existing fail-closed gate, ready for the Aug-30 promotion window.

**Steps:**
1. **Pre-register the sweep protocol FIRST** (`docs/preregistration/2026-07-nfl-v5-sweep.md`): the grid (e.g. `min_feature_importance ∈ {0.005, 0.002, 0.001, 0.0005, 0}` × optional v5-family ablations), fixed train seasons + val season, the selection rule (best val-AUC subject to the promotion-gate bar; ties → fewer features), and the bar itself = the existing `sports_promotion` gate (Δacc ≥ +0.01 ∧ ΔAUC ≥ +0.015 ∧ Brier-not-worse vs `nfl_lf4_20260711`, fail-closed). No peeking-then-choosing.
2. **Expose the pruner threshold**: `min_feature_importance=0.005` is hardcoded in `src/sibyl/cli/training.py` (~line 365) — add a `--min-feature-importance` CLI flag (default unchanged 0.005) + unit test. Small PR, panel-reviewed.
3. **Run the sweep** on gmk (`uv run sibyl train nfl --seasons ... --val-season ... --min-feature-importance X`; discover per-run wall-clock on the first run and budget accordingly; use the PG registry gotcha — run with `/etc/sibyl/env` loaded so candidates register in PG, not the JSON fallback).
4. **Evaluate** each candidate via `uv run sibyl model auto-promote nfl --candidate <id> --dry-run`; record the full grid's results in the pre-registration doc (including failures — no cherry-picking).
5. **Hold promotion** for the operator: present the winner + gate evidence; actual promotion (paper-only, ADR-005-sanctioned) on operator go, comfortably before Aug 30. Aug retrain-timer enablement stays a separate later step.

**Verify:** sweep artifacts + dry-run gate outputs recorded; winner's metrics reproduce on a re-run; no production model touched until operator sign-off.

---

## Sequencing & process

Order: **WS1 → WS2 → WS3 → WS4** (WS1 protects everything; WS2 has the Jul-20 date; WS3 is a half-day; WS4 is the sustained work). Each WS = its own worktree + PR(s); full panel review before every merge; `just safe-merge`; gmk deploy + live verification; ledger/memory updates at each close. WS1 step 3 (offsite choice) and WS4 step 5 (promotion) are explicit operator decision points.

## Explicitly NOT in scope (pre-Aug-19, panel-refused)
Dark knobs (covariance λ, μ-shrinkage k, self-consistency k) · TCA cost-model refit loop · dashboard perf leftovers (NAV downsample, PG pool, flywheel cron artifact) · 63-item wiring backlog · equities PIT-leak re-ingest (revisit Aug-20+).
