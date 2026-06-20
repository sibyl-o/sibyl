# v1.3-prep — Deep-Hedger Artifact-Integrity Hardening

**Shipped 2026-06-17, PR #973, merged to main `53a0a687`.** All 11 CI checks green.

## What & why
Gate-independent defensive hardening of the deep-hedger so v1.3 (learned hedge) is
ready the moment the ADR-005 §5 gate opens. **No NN weights ship, no gate-semantics
change** — the hedger stays on analytical baselines (ADR-012) until the gate passes
(which requires v17-cohort decorrelation, see `mem:systems/adr005_section5_honest_diversity_gate`).
This hardens the two artifact handoffs the gated path trusts.

## The two handoffs hardened
1. **eval.json** = the single artifact the §5 gate trusts to decide promotion.
   - **Gate (consumer) fail-open fixed**: NaN/Inf slipped `isinstance(...,(int,float))`
     (NaN IS a float) and `NaN<margin`/`NaN>NaN` are both False → corrupted eval
     PASSED. Now `is_finite_number` (TypeGuard) holds the gate on any non-finite/None.
   - **Cycle (producer)**: `safe_improvement_pct` (→None on degenerate/non-finite),
     `validate_eval_report` (schema+finiteness, forces gate hold on bad report),
     `atomic_write_json` (temp+os.replace). BOTH producers route through these — the
     weekly cycle (`run_deep_hedger_cycle.py`) AND the operator-invokable
     `train_deep_hedger.py evaluate`.
2. **weights+normalizer pair**: promotion did two SEPARATE atomic copies → a crash
   between left prod with new weights + stale/missing normalizer = garbage live hedge.
   Now `_atomic_copy_pair` stages both temps before any rename (all-or-nothing).
   `validate_normalizer_dim` catches a feature-count mismatch at load → fail closed
   to analytical, not a cryptic broadcast error / silent misalignment.

## Key files
- NEW `src/sibyl/trading/hedging/eval_report.py` (stdlib-only, unit-testable) — owns
  `is_finite_number`/`safe_improvement_pct`/`validate_eval_report`/`atomic_write_json`.
  The gate imports `is_finite_number` so producer & consumer share ONE finiteness
  predicate (no divergence on a safety surface).
- `hedger_gate.py`, `promote.py`, `policy_inference.py` (+`validate_normalizer_dim`),
  `futures/equity_index_beta_hedge.py` (`_load_policy` wires validation→analytical
  fallback), `scripts/run_deep_hedger_cycle.py`, `scripts/train_deep_hedger.py`.

## Design note (subtle, from review)
`validate_eval_report` treats a NEGATIVE CVaR as VALID, not corrupt: `_cvar95 =
-mean(worst 5%)`, so a profitable tail legitimately yields negative. Only non-finite
is corruption; the ratio still returns None for a <=0 denominator (gate holds), but
the report is honestly "valid". Plan: `docs/superpowers/plans/2026-06-17-v1.3-prep-deep-hedger-artifact-integrity.md`.

## Process
subagent-driven TDD (4 tasks, red→green) → 2-reviewer heavy adversarial review
(fail-closed invariant CONFIRMED — no path opens the gate) → 5 findings folded in →
3974 trading/exec/gate tests green → PR → safe-merge.

## Deferred (LOW value — pure diagnosability, NOT correctness)
vol_term failure-reason in cycle detail; status.py corrupted-log skip count; the
beta-hedge signal `learned_policy` vs `analytical_fallback` metadata flag. Not worth
doing standalone — fold in if touching those files for another reason.

## Remaining gate-independent hedge prep is now LOW-value
The high-value artifact-integrity work is DONE. The genuine next unblocker for
v1.3/v1.4/v1.5 is decorrelating the v17 cohort (the v1.2 follow-up).