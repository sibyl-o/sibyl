# v17 crypto DL cohort has NO individual skill (2026-06-18)

**Read-only gmk measurement** over each expert's full settled history in
`data/validator_outcomes.jsonl` (`signal_predicted_prob` vs `actual_outcome_yes`,
~84–91K rows each). This was Phase 0 of the v17 decorrelation plan
(`docs/superpowers/plans/2026-06-17-v17-cohort-decorrelation-experiment.md`).

| expert | n | mean_p | std_p | base | Brier | Brier-skill | AUC |
|---|---|---|---|---|---|---|---|
| crypto_tft_v17 | 91178 | 0.427 | 0.156 | 0.311 | 0.2421 | **−0.130** | 0.499 |
| crypto_mamba_v17 | 83806 | 0.071 | 0.174 | 0.320 | 0.2865 | **−0.316** | 0.621 |
| crypto_itransformer_v17 | 83821 | 0.397 | 0.103 | 0.320 | 0.2253 | **−0.035** | 0.568 |
| crypto_kan_v17 | 83806 | 0.503 | 0.123 | 0.320 | 0.2585 | **−0.188** | 0.460 |
| crypto_wavenet_v17 | 83749 | 0.460 | 0.101 | 0.320 | 0.2419 | **−0.111** | 0.533 |

mean pairwise Spearman = **0.981** (reconfirms the v1.2 §5 0.987 finding).

## Verdict (the decisive fact)
**Brier-skill is NEGATIVE for all five** — every expert is worse than a constant
base-rate predictor. AUC ~0.5 (tft/kan at/below random). They're 0.98-correlated
because they share a dominant common component with NO usable edge — not because
skillful experts agree. **Decorrelation is futile** → the decorrelation plan was
STOPPED at Phase 0; the Phase-1 levers were NOT built.

The v1.2 §5 gate `mem:systems/adr005_section5_honest_diversity_gate` holds for a
DEEPER reason than correlation: the cohort has no skill. v1.4 (DirichletStacker
re-enable) is moot until a crypto DL cohort with INDIVIDUAL skill exists — you
can't stack worse-than-baseline predictors into alpha.

## The real question (separate, deferred)
The XGBoost crypto base `crypto_v17` IS skillful (AUC 0.87, Brier 0.18,
`models/crypto_v17/metrics.json`). The DL cohort failing to ~0.5 on settled
outcomes points UPSTREAM — dead-feature dilution (CLAUDE.md says the v17
availability-filter fix may not have fully taken on the sequence path), the
sequence framing, or a degenerate deployment — NOT correlation. Whether to
investigate the no-skill DL pipeline vs set crypto DL aside is an open operator
decision. NOTE the XGBoost-vs-DL AUC gap may be partly task-framing (per-bracket
YES prob vs the base model's task), so don't over-claim "DL is broken" without
confirming same-task scoring.

## Process lesson
Running the read-only Phase-0 skill check BEFORE building the ~80 LOC of
decorrelation levers saved building machinery for a cohort with nothing to
decorrelate. Verify the premise (are they skillful?) before engineering the
intervention (decorrelate them). Classic "useful not just interesting".