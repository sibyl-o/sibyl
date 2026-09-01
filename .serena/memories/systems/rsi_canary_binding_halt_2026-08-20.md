# RSI run-3 canary: BINDING HALT (2026-08-20 12:26 EDT) — clean instrument, real verdict

**The verdict** (attempt 3, refusal-clean, finality clause applies — no future amendment may void it):

```
crit1 max-passes 0 <= 3: True
crit2 not-extreme (attained-max=True, ties included): False
crit3 per-event KS p=0.0000 > 0.01 (n_canary=10504, n_null=11513899): False
PASSED: False >>> HALT — block 1 does NOT open
```

**Instrument record**: 640/640 slots committed, ZERO instrument-terminal errors; composition 323 duplicate / 207 abstained / 104 gate-FAIL / 6 invalid_artifact / 0 pass; 72 minutes wall; verdict JSON with full provenance at `data/research/rsi_run3/canary_run3_verdict.json` (gmk), instrument sha `af20439a`. Ledgered in `docs/preregistration/2026-08-20-run3-canary-instrument-amendment.md` (attempt-3 entry, PR #1923).

**What it MEANS**: the real-LLM generator (claude-sonnet-5 bare single-turn) is decisively NOT distributionally exchangeable with the jitter-null family the crit-1 promotion threshold was calibrated on. Notable behavioral texture: the LLM duplicates heavily (323/640 — feedback-driven convergence on repeat proposals), abstains ~a third of the time, and NEVER spuriously passed the frozen gate (crit1 = 0/640). ⚠️ CORRECTION (post-verdict, verified in code): crit2's flag was a DEGENERATE TIE, not detected A-vs-F asymmetry — with zero passes everywhere all K=8 slope deltas are 0 and `_attains_signflip_max([0.0]*8) is True` vacuously; ~60% of jitter-null replicates would auto-flag identically. The 1/256 floor holds only conditional on a nonzero delta vector. The HALT rests on crit3 independently and binds regardless.

**Consequence (pre-registered) — now DRAFTED as amendment A6 (PR #1925, 2026-08-20)**: `docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md` + plan `docs/superpowers/plans/2026-08-20-llm-null-recalibration.md`. LLM-calibrated null family: yoked-donor F-stream permutation feedback (A-null stream), trajectory-atomic resampling (feedback_window=24 crosses blocks; dedup persists across blocks — source-verified), adaptive corpus 3,840–7,680 bare calls with a §2.8 frozen constants table, crit2 replaced by a bootstrap-calibrated max-p with an UNMEASURABLE/INERT/NULL-UNSTABLE degeneracy taxonomy, crit3 = empirical LOGO KS distance, launch gate = corpus COLLECTION passes ≥ 5 (endpoint viability — a zero/sparse-pass corpus is a pre-registered non-start with instrument-lane referral), A5 ceiling FROZEN in band form (k ≤ 4 over n ∈ [190,200]; anchors to the 5% CP target, never re-derived). Three panel rounds; full adjudication attached to PR #1925. **DRAFT NOT in force — operator sign-off is the gate; nothing builds before it.** NOT an instrument question anymore — three attempts used, instrument proven clean on the one that counted.

Related: `mem:handoff/_archive/session_2026-08-21_23_a7_arc_and_readjudication`, amendment doc, A6 draft (PR #1925), issue #1895 (closed with proof).
