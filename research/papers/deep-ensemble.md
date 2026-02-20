# Deep Ensemble (Seed Variance Uncertainty)

## Summary

Train N XGBoost models with different random seeds; predict with mean ± std.
Ensemble disagreement = epistemic uncertainty — the cheapest uncertainty signal available.

## Key Paper

- Lakshminarayanan et al. (2017), "Simple and Scalable Predictive Uncertainty Estimation using Deep Ensembles"
- Originally for neural nets, but the seed-variance principle applies to any stochastic learner

## Why It Works for Sibyl

XGBoost with `colsample_bytree < 1.0` and different seeds produces different feature subsets per tree.
When all 5 models agree → high confidence → full Kelly sizing.
When models disagree → high variance → shrink sizing or skip entirely.

## Implementation Sketch

```python
# trainer.py
SEEDS = [42, 43, 44, 45, 46]
for i, seed in enumerate(SEEDS):
    params["seed"] = seed
    model = xgb.train(params, dtrain, ...)
    model.save_model(f"{output_dir}/model_{i}.json")

# model.py
def predict(self, features):
    preds = [m.predict(dmatrix) for m in self._ensemble]
    mean_pred = np.mean(preds)
    std_pred = np.std(preds)
    return mean_pred, std_pred  # std feeds into Kelly shrinkage
```

## Effort: Low

- No new dependencies
- Training: 5× longer but each model trains in ~2min → total ~10min
- Inference: 5× predict calls but XGBoost predict is <1ms → negligible
- Storage: 5× model size (~5MB total vs ~1MB)

## Expected Impact

- Ensemble std correlates with prediction difficulty (high vol, regime transition, thin data)
- Shrinking Kelly by `max(0, 1 - k * std)` should reduce drawdowns 10-20%
- May slightly improve raw accuracy via bagging effect (1-2%)

## Sibyl-Specific Considerations

- v6 model uses `colsample_bytree=0.8` which already introduces randomness per tree
- 5 models is standard; 3 is too few for reliable variance, 10+ is diminishing returns
- Ensemble mean inherits Platt calibration from base model — no need to re-calibrate
- `models/crypto_v7/` would contain: `model_0.json` through `model_4.json` + `features.json` + `platt.json`
