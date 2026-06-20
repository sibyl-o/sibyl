# Scheduled: rolling-recal forward shadow-lift check + reminder (2026-06-25 / 26)

Two local launchd one-shot jobs, set up 2026-06-18, both `RunAtLoad=false` + self-removing:
1. **com.sibyl.rolling-shadow-check** — fires **2026-06-25 14:00**. Runs the check.
2. **com.sibyl.rolling-shadow-reminder** — fires **2026-06-26 09:00**. Reminds the operator to read the result.

Confirm loaded: `launchctl list | grep rolling-shadow`.

## Why local launchd (not cloud /schedule)
The check reads gmk's `data/validator_outcomes.jsonl`; cloud /schedule has no LAN route to gmk
(`mem:reference_remote_schedule_cant_reach_gmk`). Mirrors `mem:reference_gmk_postcut_deploy_job`: local
launchd → ssh gmk (unset SSH_AUTH_SOCK; `-i ~/.ssh/id_ed25519`). Result lands on the Mac where the operator is.

## Files (Mac)
- `~/.claude/jobs/rolling-shadow-check.sh` (+ `.plist` com.sibyl.rolling-shadow-check) — sshes gmk, runs an
  embedded read-only Python check, writes `~/.claude/jobs/rolling-shadow-check.log` +
  `~/Desktop/SIBYL-rolling-shadow-check.txt` + macOS notification, then self-removes.
- `~/.claude/jobs/rolling-shadow-reminder.sh` (+ `.plist` com.sibyl.rolling-shadow-reminder) — pure local
  nudge (no ssh): notification + `~/Desktop/SIBYL-REMINDER-check-rolling-recal.txt` pointing at the result,
  then self-removes. Handles the "no result (Mac was asleep on the 25th)" case by telling the operator to
  re-run the check manually.

## What the check computes
Per cohort model, on FORWARD settled rows carrying `rolling_adjusted_prob` (only present post-#990,
`mem:systems/crypto_rolling_recal_bypassed_by_event_ladder`): Brier + ECE of static band prob
(`signal_predicted_prob`) vs rolling-recalibrated band prob (`rolling_adjusted_prob`) vs
`actual_outcome_yes`. Reports n_legs AND n_events (bracket legs correlated — judge per event).

## Expectation (honest)
Cohort has no signal (AUC~0.5 — `mem:systems/v17_cohort_no_skill_finding`); a robust lift is UNLIKELY —
this confirms on forward data. Smoke-tested 2026-06-18: ssh+check ran OK, 0 rows settled yet (~2h
post-deploy). If 6/25 reports "NO forward rows settled yet", the cohort daemon stopped emitting (investigate).
If Mac asleep at fire time, launchd runs on next wake.