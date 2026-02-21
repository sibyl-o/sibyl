# Beta Calibration (3-param)

## Summary

Beta calibration fits a 3-parameter map using the beta distribution family to correct miscalibration in classifier probability outputs.
Unlike Platt scaling (which assumes a logistic/sigmoid transform), beta calibration includes the identity map as a special case, meaning it cannot worsen calibration that is already good.
The three parameters handle asymmetric miscalibration — overconfidence on the high end but underconfidence on the low end, a common XGBoost pattern.

## Key Paper

- Kull et al. (2017), "Beyond sigmoids: well-calibrated probabilities from binary classifiers with beta calibration"
- Presented at AISTATS 2017; establishes beta calibration as a strict generalization of Platt scaling with a theoretical non-degradation guarantee

## Why It Works for Sibyl

Platt scaling assumes a logistic transform — the wrong shape if the model's raw output is already approximately calibrated (like XGBoost trained with log loss objective).
Beta calibration is a strict generalization that includes the identity map as a special case: if the model is already well-calibrated, fitting beta parameters recovers a ≈ b ≈ 1 and the calibration is unchanged.
Better tail calibration is critical for Kelly sizing — miscalibration at extremes (p near 0 or 1) causes the largest sizing errors because Kelly is nonlinear.

## Implementation Sketch

```python
# domains/crypto/trainer.py — replace _fit_platt with _fit_calibration
from scipy.optimize import minimize
import numpy as np

def _fit_beta_calibration(self, probs: np.ndarray, labels: np.ndarray) -> dict:
    """Fit beta calibration: calibrated_p = sigmoid(a*log(p) - b*log(1-p) + c)"""
    def neg_log_lik(params):
        a, b, c = params
        log_odds = a * np.log(probs + 1e-9) - b * np.log(1 - probs + 1e-9) + c
        cal = 1.0 / (1.0 + np.exp(-log_odds))
        cal = np.clip(cal, 1e-9, 1 - 1e-9)
        return -np.mean(labels * np.log(cal) + (1 - labels) * np.log(1 - cal))

    result = minimize(neg_log_lik, x0=[1.0, 1.0, 0.0], method="L-BFGS-B")
    a, b, c = result.x
    return {"a": float(a), "b": float(b), "c": float(c)}

def _apply_beta_calibration(self, prob: float, params: dict) -> float:
    log_odds = params["a"] * math.log(prob + 1e-9) \
             - params["b"] * math.log(1 - prob + 1e-9) \
             + params["c"]
    return 1.0 / (1.0 + math.exp(-log_odds))
```

## Effort: Low

- 3 parameters instead of 2 (slope + intercept → a + b + c), same fitting infrastructure
- Scipy `minimize` already available in the dependency tree via scikit-learn
- Calibration file changes from `platt.json` to `calibration.json`; backward compatible via fallback

## Expected Impact

- Non-degradation guarantee: worst case is identical to Platt; best case is substantially better tail calibration
- Asymmetric calibration correction is particularly valuable for crypto (extreme probabilities near expiry)
- Improved tail calibration reduces the largest Kelly sizing errors, which compound into drawdown reduction

## Sibyl-Specific Considerations

- Current `platt.json` stores 2 values (slope, intercept); `calibration.json` would store 3 (a, b, c) — backward compatible design: if `calibration.json` not found, fall back to `platt.json` Platt scaling
- All three trainers (NFL, crypto, MLB) have a `_fit_platt()` method — rename to `_fit_calibration()` in each, or factor into a shared `domains/shared/calibration.py` utility
- Crypto v6 ECE is already ~0.03 but was calibrated with Platt; beta calibration may reduce this further, particularly in the 0.1-0.3 and 0.7-0.9 buckets where Platt shape mismatch occurs
- The beta formula `sigmoid(a*log(p) - b*log(1-p) + c)` reduces to Platt when a=b=1 — easy sanity check on fitted params
- Add beta calibration plots (predicted vs actual in reliability diagram) to the performance report in `monitoring/report.py`
