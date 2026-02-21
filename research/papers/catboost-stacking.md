# CatBoost as Stacking Member

## Summary
CatBoost uses ordered boosting (reduces prediction shift) and has better native calibration than XGBoost. Adding it as a second base model and combining both with OOF (out-of-fold) predictions into a logistic meta-learner is the first step toward a full stacking ensemble. The two models provide different "views" of the same features, capturing patterns that XGBoost alone may miss.

## Key Paper
- Prokhorenkova et al. (2018), "CatBoost: unbiased boosting with categorical features" (NeurIPS)

## Why It Works for Sibyl
XGBoost uses traditional gradient boosting which can overfit on prediction shift — CatBoost's ordered boosting mitigates this. As a stacking member, CatBoost provides diversity: when XGBoost and CatBoost disagree, the meta-learner learns to weight the more reliable one. The ensemble calibration is typically better than either base model alone, which directly improves Kelly fraction accuracy.

## Implementation Sketch
```python
from catboost import CatBoostClassifier

cb = CatBoostClassifier(iterations=500, depth=6, learning_rate=0.05, verbose=0)
cb.fit(X_train, y_train, eval_set=(X_val, y_val), early_stopping_rounds=50)

# OOF predictions for meta-learner
oof_xgb = cross_val_predict(xgb, X, y, cv=cv, method='predict_proba')[:, 1]
oof_cb = cross_val_predict(cb, X, y, cv=cv, method='predict_proba')[:, 1]
meta_X = np.column_stack([oof_xgb, oof_cb])
meta_model = LogisticRegression().fit(meta_X, y)
```

## Effort: Low
- CatBoost is a drop-in alongside XGBoost in the trainer
- New optional dep: `catboost` (add to `sibyl[ml]` extras)
- Modify `src/sibyl/domains/crypto/trainer.py` to train CatBoost alongside XGBoost
- Modify `src/sibyl/domains/crypto/model.py` to load both models and apply meta-learner at inference

## Expected Impact
- Better calibration than XGBoost alone — directly improves Kelly fraction accuracy
- OOF stacking prevents leakage from meta-learner training
- First step toward full stacking-ensemble (adding LightGBM as a third base model)
- CatBoost's ordered boosting especially helps on the smaller NFL and MLB datasets

## Sibyl-Specific Considerations
- CatBoost handles NaN natively — no imputation needed; `_safe_merge` NaN features are handled gracefully
- Training time: CatBoost ~2x XGBoost for same data, but ordered boosting often needs fewer trees (500 vs 1000)
- Start with crypto domain (most data, most mature pipeline) before expanding to NFL/MLB
- Code targets: `src/sibyl/domains/crypto/trainer.py` (train CatBoost alongside XGBoost), `src/sibyl/domains/crypto/model.py` (load both + meta-learner)
- Platt calibration should be applied to the meta-learner output, not to each base model individually
- OOF predictions must respect temporal ordering — use the same temporal CV splits as the primary XGBoost training
