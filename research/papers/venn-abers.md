# Venn-ABERS Calibration

## Summary

Replace Platt scaling (2-parameter logistic) with distribution-free Venn-ABERS calibration.
Produces a probability interval [p0, p1] — not just a point estimate — which directly
measures calibration uncertainty.

## Key Papers

- Vovk, V. & Petej, I. (2014), "Venn-Abers Predictors", arXiv:1211.0025
- SC-CP, NeurIPS 2024 — combines Venn-ABERS with split conformal prediction

## How It Works

1. Sort calibration set by model score
2. For each possible label assignment {0, 1} to the test point:
   - Fit isotonic regression on calibration + augmented test point
   - Read off calibrated probability
3. This produces two calibrated probabilities: p0 (assuming label=0) and p1 (assuming label=1)
4. Point estimate: `p = p1 / (1 - p0 + p1)` (harmonic mean variant)
5. Interval: `[p0, p1]` — width measures calibration uncertainty

## Why Better Than Platt Scaling

| Aspect | Platt | Venn-ABERS |
|--------|-------|------------|
| Assumptions | Logistic-shaped scores | None (distribution-free) |
| Parameters | 2 (A, B) | Non-parametric (isotonic) |
| Output | Point estimate | Interval [p0, p1] |
| Tail behavior | Can be miscalibrated | Guaranteed valid |
| Sample efficiency | Needs ~1000 samples | Works with ~200 |

## Implementation Sketch

```python
# pip install venn-abers
from venn_abers import VennAbersCalibrator

# trainer.py :: _fit_calibration()
calibrator = VennAbersCalibrator()
calibrator.fit(X_cal_scores, y_cal)
joblib.dump(calibrator, output_dir / "venn_abers.joblib")

# model.py :: predict()
scores = self._model.predict(dmatrix)  # raw scores
p0, p1 = self._calibrator.predict_proba(scores)  # interval
point_est = p1 / (1 - p0 + p1 + 1e-10)
interval_width = p1 - p0  # uncertainty measure
```

## Effort: Low

- One new dep: `venn-abers` (small, pure Python)
- Replace `_fit_platt()` → `_fit_venn_abers()` in trainer
- Replace `_apply_calibration()` in model
- Save `venn_abers.joblib` alongside model (replaces `platt.json`)

## Expected Impact

- Better tail calibration → more accurate edge estimation at extremes
- Interval width → free uncertainty signal for Kelly sizing
- ~1-3% improvement in ECE (Expected Calibration Error)

## Sibyl-Specific Considerations

- Current Platt: `coef=1.061, intercept=-0.176` (nearly identity — model already well-calibrated)
- Venn-ABERS may not improve point estimates much (Platt is already good), but the INTERVAL is the value
- Interval width → direct input to Baker-McHale shrinkage or Bayesian Kelly
- NFL win_prob uses Normal CDF calibration — different calibration pipeline, adapt separately
- `platt.json` backward compat: keep loading old format, prefer Venn-ABERS if `venn_abers.joblib` exists
