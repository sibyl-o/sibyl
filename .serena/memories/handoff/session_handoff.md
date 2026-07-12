# Session handoff — 2026-07-12 (evening) (crypto v17 signal-viability → recalibration; #1313/#1314/#1315)

All paper, no live-capital change. The earlier same-day arc (crypto-flywheel pulse-freeze #1303 + the 28→3 worktree cleanup) is archived at `mem:handoff/session_handoff_2026-07-12_crypto-flywheel-cleanup`. Full detail of THIS arc: `mem:project-v17-signal-viability-2026-07-12` (auto-memory) + `docs/SESSION_LOG.md` (2026-07-12 evening entry).

## 1. Crypto v17 signal-viability — MEASUREMENT REFRAMED THE PROBLEM (#1314, #1315 MERGED)
Asked to scope+execute a plan to **decorrelate** the v17 DL cohort (0.987 corr, §5 gate holds). Panel (6/6) said "polishing noise, measure first." Built a Phase-0 signal-viability diagnostic (`scripts/diagnose_crypto_cohort_signal.py` + `src/sibyl/domains/crypto/diagnostics/signal_viability.py`) via SDD; panel found 7 real defects pre-merge (bool-filter, multiplicity/Bonferroni, circular-bootstrap, NaN-skill, verdict-precedence, near-const gate, horizon-coverage), all fixed.
- **FINDING on 523,800 real settled gmk rows: `RECALIBRATABLE_SIGNAL`.** Every member has NEGATIVE Brier-skill, but **3 of 5 have statistically-significant positive rank-IC at Bonferroni α=0.01** (mamba +0.173 CI[0.133,0.229] AUC 0.609; itransformer +0.120; wavenet +0.081). The cohort RANKS with real signal but on a crushed probability scale — mamba serves mean 0.067 / median 0.000 / 86% <0.1 vs a 0.295 base rate. **It's a CALIBRATION problem, not decorrelation and not no-signal.**
- Tool now reports rank-IC (calibration-free) + a `RECALIBRATABLE_SIGNAL` verdict (#1315). **ROADMAP v1.4 prerequisite corrected: "recalibrate the v17 cohort", NOT "decorrelate."**
- Part B root cause: `SingleExpertPredictor.predict()` DOES apply a `BetaCalibrator` (present on all 5 gmk models) but it was fit on the skewed training-cal split → can't stretch the crushed scale to the live base rate. `rolling_calibration.py` recalibrator is noted "inert for real brackets."

## 2. OPEN — the recalibration BUILD (IN PROGRESS this session)
The next action, operator-greenlit: **isotonic/Platt recalibration of the v17 members on LIVE settled outcomes** — mathematically guaranteed to improve Brier-skill because rank-IC is positive (isotonic on a positively-ranked predictor can only help). Design: fit per-member on the 523K settled rows (or a rolling window / held-out), write a new calibrator sidecar the `SingleExpertPredictor` loads (or fix the rolling recalibrator's "inert for brackets" gap), shadow-only (new model_ids or sidecar; NO production v16b impact), re-measure with `diagnose_crypto_cohort_signal.py` (verdict must flip toward POSSIBLE_SIGNAL / positive Brier-skill). Worktree for this work: `sibyl-recal` (branch `claude/sync-recal-2026-07-12` holds the /sync docs; recal build gets its own branch).

## Methodology lesson (reusable)
**rank-IC (calibration-FREE) distinguishes "miscalibrated signal" (recalibrate) from "no signal" (discard); Brier-skill conflates ranking + calibration.** A negative Brier-skill with a positive rank-IC CI = recalibrate, don't decorrelate/reformulate/discard. Panel PRIOR was wrong, measurement PROOF wasn't — measure on real data before concluding.

## Also this arc (#1313)
`/sync` doc pass: folded the July measurement arc (ADR-021/023) into the 4-week-stale ROADMAP; resolved the economics feature count against source (83 extractor / 15 Bayesian-v3-model / 26 FRED) across README/CLAUDE/Serena/`features.py` docstring.

## Standing constraints (unchanged)
Paper-only; promotion operator-gated. Integer cents. Measurement fail-soft / gates fail-closed / never fabricate. Primary checkout git-READ-ONLY (worktrees; `git -C <literal-path>`; `SIBYL_ALLOW_MAIN_GIT=1` only for deliberate main maintenance). Panel ALL legs (`providers=""`) before ANY merge; adjudicate vs source (panel = prior, code = proof). `just safe-merge` (integration = advisory; mark draft PRs `gh pr ready` first). Single-line commits, no attribution. `just pre-push` before push. gmk deploy = FF pull + `systemctl --user restart sibyl-dashboard`. Subagents: commit-only, NO push/PR/merge/gh (controller keeps those); verify ground truth before trusting agent self-reports.

Prior arcs (unchanged): `mem:handoff/session_handoff_2026-07-12_crypto-flywheel-cleanup` (pulse-freeze + cleanup); `mem:handoff/session_handoff_2026-07-09_wave3-flywheel-cycle` (Aug-19 decision protocol #1240, ECE re-check ~Jul 20).
