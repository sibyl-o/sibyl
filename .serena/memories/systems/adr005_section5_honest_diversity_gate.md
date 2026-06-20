# v1.2 — Honest ADR-005 §5 Gate (DL-cohort diversity)

**Shipped 2026-06-17, PR #972, merged to main `fb9b2e11`.** All 11 CI checks green.

## What & why
ADR-005 §5 gates the dangerous unfreezes (DirichletStacker re-enable, dl_expert
auto-promotion, OCaml deep-hedger NN, PPO RL execution) behind "≥5 **diverse** DL
experts + ≥100 settlement ticks / ≥3 domains." Only the COUNT was coded — five
near-identical correlated experts passed as "diverse." v1.2 adds a prediction-
**decorrelation** precondition so the gate enforces the word "diverse."

**Empirical finding (measured on gmk live data):** the live v17 crypto cohort —
TFT/Mamba/iTransformer/KAN/WaveNet (`stacker_gate.COHORT_MEMBERS`) — is **mean
pairwise Spearman 0.987** (max 0.997). Five architectures collapsed to near-
identical predictions. The honest gate now correctly **HOLDS** until decorrelated.

## Implementation (single choke point)
- `research/tournament.py::cohort_prediction_correlation` — reads
  `data/validator_outcomes.jsonl`, aligns each cohort `model_id`'s
  `signal_predicted_prob` on `contract_id`, mean/max pairwise Spearman. Uses the
  tie-robust `festina/_stats.rank_correlation` (NOT a hand-rolled Spearman — tie
  bias matters at the 0.95 bar). Returns `n_experts_in_pairs` = experts that
  actually contributed a correlation.
- `learning/adr005_gate.py` — `DIVERSITY_MAX_PAIRWISE_CORR=0.95`
  (`SIBYL_ADR005_DIVERSITY_MAX_CORR`), `MIN_DIVERSITY_OVERLAP=30`,
  `dl_expert_model_ids()`, `cohort_diversity_ok()` (default `diversity_fn`, lazy-
  imports tournament to avoid cycle). New precondition in
  `evaluate_adr005_preconditions`: pass iff `count≥5 AND mean_pairwise<0.95 AND
  n_experts_in_pairs≥min_dl_experts AND settlement-signal`. Checked AFTER count,
  BEFORE settlement. New reason `insufficient_diversity`.
- **Fail-closed everywhere**: insufficient overlap / read error / empty cohort /
  NaN / boundary (mean==0.95) → NOT diverse → gate HOLDS. The load-bearing line is
  `mean_pairwise = sum(corrs)/len(corrs) if corrs else None` (None, not 0.0).
- All 3 §5 consumers inherit via the choke point: tournament dl_expert auto-promote
  (`tournament.py:~799`), `hedger_gate`, `rl_deploy_gate` (latter two forward a new
  injectable `diversity_fn` param, same pattern as count/settlement fns).

## Heavy adversarial review (2 reviewers, 4 lenses) — both findings fixed
1. CRITICAL: original `_spearman` used ordinal ranks (tie-biased) → replaced with
   `rank_correlation`. A low-biased corr is the gate-OPENING direction.
2. Tightening: a decorrelated 2-of-5 **serving** sub-cohort could pass "≥5 diverse"
   (count reads registry, diversity reads predictions) → added
   `n_experts_in_pairs≥min_dl_experts`. Plus bool-guard on the numeric filter,
   last-write-wins doc, reason-comment fixes.

## Surfaced v1.4 prerequisite (NOT v1.2 scope — the real next blocker)
The gate now correctly holds → DirichletStacker re-enable (v1.4) + deep-hedger
(v1.3) + PPO (v1.5) stay blocked until the v17 cohort is **genuinely decorrelated**
(different seeds / feature-subsets / objectives, or replace collapsed members) so
mean pairwise corr < 0.95. The count-only gate was hiding this. This is the
recommended next task on the v1.x ladder.

See `mem:plans/v17-cohort-training`. Related: ADR-005 §5, `docs/ROADMAP.md`.