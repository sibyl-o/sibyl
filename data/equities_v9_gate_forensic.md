# Equities v9 Candidate Gate — Forensic Audit (2026-05-02)

## Summary

Three v9 candidates auto-promoted under the pre-2026-05-02 single-metric
ratio gate (rank_ic / v7_rank_ic ≥ 1.05). Recomputing against a multi-metric
gate (IC + IR + hit_rate, each must be within 5% of the v7 baseline) shows
**none of the three should have been auto-promoted**. The single-metric
gate let through models with materially worse risk-adjusted performance.

## Baseline (production v7)

| Metric | Value |
|---|---|
| `rank_ic` | 0.139116 |
| `rank_ic_ir` | 1.0559 |
| `hit_rate` | 0.8986 |
| `monotonicity` | 0.7 |
| `n_test` | 17,070 |

## v9 Candidates

| Model | IC | IR | Hit | IC ratio | IR ratio | Hit ratio | Old gate | New gate |
|---|---|---|---|---|---|---|---|---|
| `equities_v9_20260428` | 0.1509 | 0.8777 | 0.7919 | **1.085** | 0.831 | 0.881 | promote | **ASK** |
| `equities_v9_20260430` | 0.1732 | 0.9557 | 0.7551 | **1.245** | 0.905 | 0.840 | promote | **ASK** |
| `equities_v9_20260502` | 0.1567 | 0.9111 | 0.7500 | **1.127** | 0.863 | 0.835 | promote | **ASK** |

The new gate (multi-metric, all three ratios ≥ 0.95 with IC ≥ 1.05 for auto)
classifies all three as ASK — operator must explicitly decide whether the IC
gain is worth the consistency (IR) and accuracy (hit_rate) regression.

## Diagnosis

The v9 retrain configuration shifted the bias-variance tradeoff:

- **+8–25% mean IC** but **−10–17% IR** = more variance per unit signal.
- **−8 to −15 percentage points hit_rate** = directional accuracy
  collapsed from 90% to 75–79%.

A model with higher IC but lower IR and hit can produce *worse* live PnL
because it's right less often, with bigger swings when it's wrong. Sharpe ≈
mean / σ; v9 increased mean (IC) and σ (lower IR) — net effect on Sharpe is
roughly neutral or slightly negative.

## Action

1. **Gate hardened** — `scripts/retrain_equities_taskflow.sh` now reads
   IR and hit_rate from each candidate's metadata.json and requires all
   three ratios to clear ≥ 0.95 with IC ≥ 1.05 for auto-promote. Single-
   metric regressions downgrade to ASK.

2. **Existing v9 candidates** — flagged as `experimental` in the registry.
   Do not advance to `shadow_production` without operator approval and
   either (a) DSR computation showing material improvement vs v7, or (b)
   evidence that the IR/hit regression is a fixture of v9's longer training
   window rather than a real degradation.

3. **Open work** — DSR (Bailey/López de Prado deflated Sharpe) and
   PBO (probability of backtest overfitting) are not yet emitted by the
   equities trainer's metadata. Adding both would let the gate require
   `DSR > 0.5 AND PBO < 0.15` per the original audit recommendation.

## Files

- `scripts/retrain_equities_taskflow.sh` — multi-metric gate.
- `models/equities_v9_2026{0428,0430,0502}/metadata.json` — candidate metrics.
- `models/equities_v7/metadata.json` — production baseline.
- `src/sibyl/research/tournament.py:auto_promote_eligible` — the
  Tournament path's stricter (DSR + streak + IC delta) gate; equities does
  not currently route through this, but should once DSR is computed.
