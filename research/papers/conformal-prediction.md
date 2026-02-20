# Conformal Prediction Sets

## Summary

Add finite-sample-valid prediction intervals via split conformal prediction (SC-CP) or MAPIE.
Guaranteed coverage: "with 90% probability, the true prob is in [0.58, 0.72]".

## Key Papers

- Barber et al. (2024), "Split Conformal Prediction under Data Contamination"
- Kato, M. (2024), "Conformal Prediction for Probability Estimation" (CPPS)
- Angelopoulos & Bates (2023), "Conformal Prediction: A Gentle Introduction"

## How It Works

1. **Split**: Reserve calibration set from temporal validation data
2. **Score**: Compute nonconformity scores on calibration set: `s_i = |y_i - p_hat_i|`
3. **Quantile**: Find `q` = `ceil((1-alpha)(n+1))/n`-th quantile of scores
4. **Predict**: For new point with prediction `p_hat`, interval is `[p_hat - q, p_hat + q]`

For probability estimation specifically (CPPS variant):
- Score function uses cross-entropy or Brier-based nonconformity
- Interval is guaranteed to contain true conditional probability at rate `1-alpha`

## Why It Matters for Trading

- Kelly sizing is EXTREMELY sensitive to probability estimation error
- A 5% error in probability estimate → 20-40% error in optimal bet size
- Conformal intervals let us bound the worst-case Kelly instead of hoping the point estimate is right
- Conservative Kelly = use lower bound of interval → protects against model overconfidence

## Implementation Sketch

```python
# trainer.py — split validation into calibration + test
X_val, X_cal, y_val, y_cal = temporal_split(X_val_full, y_val_full, cal_frac=0.3)

# Compute nonconformity scores on calibration set
cal_preds = model.predict(X_cal)
scores = np.abs(y_cal - cal_preds)

# Store quantile for inference
alpha = 0.10  # 90% coverage
q_hat = np.quantile(scores, np.ceil((1 - alpha) * (len(scores) + 1)) / len(scores))

# model.py — at inference
def predict_with_interval(self, features, alpha=0.10):
    p_hat = self._predict_point(features)
    lower = max(0.0, p_hat - self._conformal_q)
    upper = min(1.0, p_hat + self._conformal_q)
    return p_hat, lower, upper
```

## Effort: Medium

- Need to split existing temporal validation into calibration + evaluation
- MAPIE library handles this but adds a dependency
- Manual implementation is ~50 lines (no external dep needed for basic SC-CP)

## Expected Impact

- Rigorous uncertainty quantification (not just heuristic)
- Kelly sizing respects worst-case probability → fewer large losses
- Pairs with Bayesian Kelly for optimal integration

## Sibyl-Specific Considerations

- Temporal split is already in trainer — need a second split within the validation window
- Calibration set size matters: need 200+ samples for tight intervals at alpha=0.10
- Crypto trainer has ~2000 validation samples → plenty for 600 cal + 1400 test split
- NFL trainer has ~272 validation samples → marginal; may need alpha=0.20 for wider intervals
- Conformal intervals are marginal (not conditional) — valid on average, not per-regime
- Depends on Venn-ABERS (2.1) for the base calibration to be non-parametric
