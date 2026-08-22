# Session handoff — 2026-08-21/22 (worktree pure-enchanting-pnueli, the A7 arc)

## What this session did (two days, one arc)

**A6 criteria lane closed TERMINAL → A7 instrument-lane amendment designed, signed, and FULLY implemented — 18 PRs merged (#1935, #1940, P-A7-1…7b = #1941–#1957), panel rounds 9–24, every round adjudicated vs source both directions.**

1. **A6 endgame (08-21 morning):** overnight C1 collection completed 3 rounds / 3,840 calls / zero errors → round-3 boundary derive crashed on the latent `_strictly_monotone` zip bug → repaired under operator §4 RULING (#1935) → relaunch executed the full path → **TERMINAL: `pass_fraction_endpoint_inviable_at_feasible_scale`** (0 passes/3,840; ~88% dups). Sealed corpus `1786bbce…` at gmk:data/research/rsi_run4/attempt2/.
2. **A7 amendment** (`docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md`, v2.1 IN FORCE): measurement-lane score S = min over 11 legs of mean signed log-score delta; PASS = S > bar_M (f-referenced (1−α)-quantile, α_pass=0.10); 5-token channel (MRG1/2/3/DUPE/INEL + NONE sentinel); three streams f/a_own/a_null; per-block worlds; deploy-lane gate untouched. Operator signed 08-21 12:12 EDT (Q1 α=0.10, Q2 yoked diag ON, Q3 a_own accepted +50%).
3. **Implementation** — new modules in `src/sibyl/research/rsi_experiment/`: a7_constants (signed surface), a7_channel (fixed-width records, prompt v3), runner A7 slot pipeline, a7_collector (3 streams + seal/fidelity/audit layer), a7_bar (partition + BarCertificate), a7_corpus (strict grid loader), a7_sufficiency (§2.7 ceilings), a7_derive (frozen-order spine), a7_replicates (a_own→ADAPTIVE pseudo-canaries, per-(rep,pair,block) worlds), a7_criteria (crit1/2/3+A5 bound to (S,bar_M)), a7_sweep (certified pre-launch sweep + leg-degeneracy), a7_prelaunch (envelope equality, §2.9 decision MC, slot budget, extension independence, η freeze, bundle gate bit). Scripts: `rsi_derive_criteria_a7.py` (frozen, exits 0/2/3/1), `rsi_a7_prelaunch_artifacts.py`, `rsi_a7_collect.py` (driver, A6 preconditions verbatim + precondition-0 + 27-file freeze tables + CI freeze-ratchet test).
4. **Headline panel catches:** round 20 — identity/proximity evaluate at REALIZED cells (statuses NOT world-independent; 3 legs + my docstring overturned); round 21 — sweep quantile bars tautological (non_powerable was dead code); round 22 — null-injection knob provably inert vs the real trigger; round 23 — re-verify-and-re-mark was a verification bypass (verify-returns-digest; marker-mismatch refuses); round 24 — freeze not dependency-closed (now 27 files incl. claude_cli.py), precondition-0 provenance-bound.

## IN FLIGHT right now

- **gmk pid 2732935**: `rsi_a7_prelaunch_artifacts.py` (started 08-22 08:27, 99.9% CPU niced, ~11h in as of 19:20). The sweep at run-3 geometry scale (~1,500 events × 418k gate evals) is a 10–20 CPU-hour job; empty log = block buffering (NORMAL). Output lands in gmk:data/research/rsi_run4_a7/prelaunch/{sweep_artifact,prelaunch_bundle}.json. A local watcher notifies on completion.
- **Staged locally** (scratchpad `gen_freeze_record.py`): the freeze-record generator — re-verifies all 27 table hashes, then appends the §5.3 record (code shas + artifact shas + verdicts + launch command) to the amendment doc. Runs after the artifacts are fetched.

## NEXT STEPS (in order)

1. Artifact run completes → fetch both JSONs from gmk → run gen_freeze_record.py → docs PR (light panel) → merge → gmk pull.
2. **If gates NOT green** (sweep ≠ satisfiable / blocked / bundle not ok): freeze must NOT complete; α_pass or the leg set re-adjudicated per amendment — back to the operator.
3. **LAUNCH = OPERATOR CHECKPOINT.** Zero calibration calls until dro signs. Command is in the freeze record (systemd-run pattern with EnvironmentFile + SIBYL_CLAUDE_CLI_BIN + PATH — the 08-20 lesson).
4. Collection: 1,920 calls/round ≈ 3.6 h, min 3 / cap 6 rounds → seal → BarCertificate → run-4 pre-registration.

## Standing cautions

- **CI freeze ratchet:** ANY edit to the 27 frozen files (incl. `claude_cli.py`!) reddens `TestDriverFreezeTables` until the tables + freeze record are deliberately re-issued. Intended friction during the finite collection window; relax at amendment closeout.
- `SUPERSESSION_RULING_REF` is BLANK in the A7 driver — derivation-surface drift across launches refuses until an amendment ruling is recorded.
- Carried non-A7 items: producer five-green-sessions arc (task #10, Fri+Mon); Wave-3b §9 amendment #2 files Mon 08-24 (task #12); MIN_CREDIT_CENTS starvation operator call.
- Panel ops: dump RAW legs to scratchpad before adjudicating (panel_roundNN.txt files exist for rounds 20–24); `gh run watch <id> --exit-status`, never `pr checks --watch`; token-URL pushes don't update origin-tracking refs.
