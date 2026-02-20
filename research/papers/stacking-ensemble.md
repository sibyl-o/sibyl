# Stacking Ensemble (XGBoost + LightGBM + CatBoost)

## Summary

Train 3 GBDT variants (XGBoost, LightGBM, CatBoost), use out-of-fold predictions
as features for a logistic regression meta-learner.

## Key Paper

- Wolpert, D.H. (1992), "Stacked Generalization", Neural Networks 5(2), 241-259

## Why Stacking Works

Each GBDT implementation has different inductive biases:

| Library | Tree Growth | Splits | Bias |
|---------|-------------|--------|------|
| XGBoost | Level-wise | Histogram | Conservative, strong regularization |
| LightGBM | Leaf-wise | GOSS + EFB | Aggressive, faster, better on large data |
| CatBoost | Ordered boosting | Symmetric | Better on categorical features |

Stacking captures complementary biases:
- Where XGBoost and LightGBM agree → high confidence
- Where they disagree → meta-learner learns which to trust in which context

## Training Procedure

```
1. K-fold temporal split (expanding window):
   Fold 1: Train 2020-2022, Val 2023
   Fold 2: Train 2020-2023, Val 2024
   Fold 3: Train 2020-2024, Val 2025

2. For each fold, for each base model:
   - Train on fold's training set
   - Predict on fold's validation set (OOF predictions)

3. Stack OOF predictions:
   Meta features = [xgb_pred, lgb_pred, catboost_pred]
   Meta labels = original labels
   Meta learner = LogisticRegression(C=1.0)

4. Final inference:
   - Train all 3 base models on full training set
   - Get predictions from all 3
   - Feed to meta-learner → final calibrated probability
```

## Implementation Sketch

```python
# trainer.py
from lightgbm import LGBMClassifier
from catboost import CatBoostClassifier

base_models = {
    "xgb": XGBClassifier(**xgb_params),
    "lgb": LGBMClassifier(**lgb_params),
    "cat": CatBoostClassifier(**cat_params, verbose=0),
}

oof_preds = {name: np.zeros(len(X_train)) for name in base_models}

for fold_idx, (train_idx, val_idx) in enumerate(temporal_cv.split(X_train)):
    for name, model in base_models.items():
        model.fit(X_train[train_idx], y_train[train_idx])
        oof_preds[name][val_idx] = model.predict_proba(X_train[val_idx])[:, 1]

meta_X = np.column_stack([oof_preds[name] for name in base_models])
meta_model = LogisticRegression().fit(meta_X, y_train)
```

## Effort: Medium

- New deps: `lightgbm`, `catboost` (both optional extras)
- LightGBM: ~1MB installed, fast training
- CatBoost: ~200MB installed, slower training but good on categoricals
- Training time: 3× base model time + meta-learner (negligible)

## Expected Impact

- 2-5% AUC improvement over single XGBoost
- More importantly: better calibration from meta-learner → better Kelly sizing
- Stacking is the most reliable ensemble method (well-understood theory)

## Sibyl-Specific Considerations

- Crypto v6 already at 0.893 AUC → stacking might push to 0.91+
- LightGBM and CatBoost accept same feature matrix (pandas DataFrame)
- CatBoost handles missing values natively (no need for fillna on supplementary features)
- Meta-learner (logistic regression) is naturally calibrated → may replace Platt scaling
- `pyproject.toml` needs `[stacking]` optional dep group: `lightgbm`, `catboost`
- Model artifacts: `models/crypto_v8/` with `xgb.json`, `lgb.txt`, `cat.cbm`, `meta.joblib`
- Inference latency: 3× predict calls but all <1ms → still negligible vs poll cycle
- NFL domain: can benefit too, but 92 features × 3 models might overfit on 272 val games
