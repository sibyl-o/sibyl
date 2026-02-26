# Session Handoff

## Last Completed
- Crypto v10 trained: 118 features (Phase 1-6), 32 survive Boruta, 0.883 AUC, PBO 0.867
- Decision gate: AUC +0.0045 < 0.01 threshold → Phase 8 (Deep Learning) should proceed
- New surviving features from M1: amihud_illiquidity_20d, roll_spread_60d, month_cos
- 5859 tests passing, 113 crypto features, 93/144 registry items implemented

## v10 vs v9 Comparison
| Metric | v9 | v10 | Delta |
|--------|-----|------|-------|
| AUC | 0.8785 | 0.8830 | +0.0045 |
| Accuracy | 77.47% | 76.97% | -0.50% |
| PBO | 0.800 | 0.867 | +0.067 |
| Features | 51/93 | 32/118 | more aggressive pruning |

## Phase 7: Study-Only (no code)
See plan for reading list. No builds required.

## Phase 8: Deep Learning (conditional, approved by decision gate)
- foundation-model-finetune (Chronos on crypto OHLCV → 6th DirichletStacker expert)
- neural-regime-detector (LSTM soft assignment → replace HMM)

## Branch State
- On `main`, clean