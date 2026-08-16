# Session 2026-08-15/16 — wait-work waves + the roadmap answer

Full narrative: WORKLOG.md (2026-08-10 week) + docs/SESSION_LOG.md (08-15/16
entry). This memory carries the ROADMAP STATE future sessions will ask for.

## RSI — where we are (as of 08-16 morning)
Run-3 null suite computing since 08-14 17:30 (~42h+; model undershot K=8
per-rep cost; healthy, ~85% CPU-bound, hook-protected through 6 deploys).
Frozen sequence on completion: capture read-only → REPLAY (~30-35h, HOLD CI)
→ field-exact identity check → binding pooled verdict (`rsi_pool_verdict.py`)
→ crit-1/crit-3 derivation → canary (640 real-LLM proposals, HALT on any of 3
criteria) → block 1 no earlier than the frozen 2026-08-19 look. Calendar
aligns: verdict ~08-18/19, canary 08-19, block 1 ~08-20 if all passes.
Protocol: docs/preregistration/2026-08-15-run3-replay-persistence.md.

## v1.1 — measurement-bound, ~late September 2026
M1 ✓ MET+closed (mlb look-1). M5 SKIP, M6 WARN (mechanical at cut).
- M2 FAIL, the long pole: Path-R chain (dx sizing fix + #6→#7→#47 ownership +
  arms-restart decision) then a successor campaign re-accrues the 30-row
  floor ⇒ ≥30 observation days after ~1-2wks eng. The 08-19 look yields a
  Family-A TERMINATION ruling (standing Path-R default).
- M4 FAIL, accrual-bound: MLB in season; weekly retrain (#1852-hardened)
  mints ADR-025 §4 candidates; n=100 forward-gate pass ≈ 2-3 weeks of slate
  ⇒ M4 ~early-mid September. (NHL offseason until October.)

## v1.2 — already SHIPPED (2026-06-17); only the TAG is queued
No mechanism work outstanding: `evaluate_adr005_preconditions` enforces cohort
decorrelation (<0.95 mean pairwise Spearman) fail-closed across all 3 §5
consumers. The v17 cohort's 0.987 is the gate WORKING; decorrelating it is a
**v1.4** prerequisite (reframed 2026-07-12 to signal viability). The ladder is
ordered, so a v1.2 tag needs v1.1 cut first ⇒ early Oct if v1.1 cuts late Sept.
Do not re-plan v1.2 mechanism work.

## This week's queue (expanded in TODOS as RSI-1..3 / REL-1..5)
1. Replay on run-3 completion (CI quiet) [RSI-1]. 2. 08-19 decision look +
#1618 post-look ADR [RSI-2]. 3. Canary, post-verdict [RSI-3]. 4. Re-run
contention-killed weeklies (MLB retrain FIRST — it feeds M4) [REL-1]. 5. The
M2 lever = Path-R work [REL-2]. 6. Operator: +1242c reseed decision (#1844)
[REL-3]. 7. #1842+#1845 ownership/outbox arc, then #1834 [REL-4]. 8. #1545
[REL-5].

## Standing state
Zero open PRs; 18 PRs merged+deployed across 08-15/16 (gmk a2dc8b75); #1853
closed as fabricated; TODOS carried 12 real items out of the #1835
reconciliation and this session queues 8 more (20 open post-merge); #1810
validated live
(honest INCOMPLETE exit-2 on a starved backend). Lesson encoded in WORKLOG:
a 12-core research run and the weekly cadence cannot share the box.
