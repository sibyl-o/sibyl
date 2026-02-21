# Brier-Optimized Model Selection

## Summary

Selecting machine learning models based on Brier score rather than AUC or accuracy produces substantially better betting ROI.
Walsh & Joshi (2024) demonstrate a +34.69% ROI for Brier-selected models versus -35.17% ROI for accuracy-selected models in sports betting.
Brier score is a proper scoring rule that simultaneously rewards both calibration and accuracy, aligning model selection with prediction market profit.

## Key Paper

- Walsh & Joshi (2024), "ML for sports betting: should model selection be based on accuracy or calibration?" — https://arxiv.org/abs/2303.06021
- Tested across multiple sports datasets; Brier-selected models dominated across all ROI metrics

## Why It Works for Sibyl

Prediction markets pay based on calibration quality, not classification accuracy — a model that says "60% likely" and is right 60% of the time generates more edge than one with higher accuracy but poor probability estimates.
Brier score penalizes both overconfident wrong predictions and underconfident correct ones, making it the natural objective for Kelly-sized positions.
AUC measures only rank ordering of predictions and is blind to probability scaling, which is exactly what Kelly sizing depends on.

## Implementation Sketch

```python
# trainer._tune_hyperparams() — replace AUC with Brier score
from sklearn.metrics import brier_score_loss

def _evaluate_params(self, params, X_val, y_val):
    model = xgb.train(params, dtrain, ...)
    probs = model.predict(dmatrix_val)
    # Brier score: lower is better — negate for argmax selection
    brier = mean_squared_error(y_val, probs)
    return -brier  # higher = better for selection logic

# In grid search loop
best_metric = float("-inf")
for params in param_grid:
    score = _evaluate_params(params, X_val, y_val)  # returns -brier
    if score > best_metric:
        best_metric = score
        best_params = params
```

## Effort: Low

- 1-line change per trainer (crypto, nfl, mlb) — swap `roc_auc_score` for `brier_score_loss`
- No new dependencies — `brier_score_loss` is in sklearn.metrics
- Re-training required to validate improvement; backward compatible with existing model format

## Expected Impact

- NFL model (AUC 0.677) likely benefits most — lower AUC suggests ranking is already imperfect, calibration may be similarly off
- Crypto v6 already has decent calibration (ECE ~0.03) but was selected on AUC — marginal gain expected
- MLB models are untrained in production; applying Brier selection from the start is the clean path

## Sibyl-Specific Considerations

- All three trainers (NFL, crypto, MLB) use `roc_auc_score` in `_tune_hyperparams()` — three identical 1-line changes
- Brier score range is [0, 0.25] for binary problems; log it alongside AUC in MLflow for tracking both
- Platt calibration is applied post-training — Brier-selected base model + Platt gives double calibration benefit
- `monitoring/calibration.py` already computes ECE; Brier score is a complementary metric (add to performance report)
- NFL v4 and crypto v6 are production models — retrain as v5 and v7 respectively to validate before swapping
