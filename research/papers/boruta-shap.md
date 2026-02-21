# Boruta-SHAP Feature Selection

## Summary
Current feature pruning in Sibyl uses `feature_importance > threshold`, which is arbitrary. Crypto went from 56 to 36 features this way. Boruta-SHAP replaces that threshold with statistical rigor: it creates shadow features (permuted copies), computes SHAP values for real vs shadow features, and runs a statistical test (p-value) per feature. Rejected features are provably no better than random noise.

## Key Paper
- Keany (2020), "BorutaShap: wrapper feature selection combining Boruta with SHAP"

## Why It Works for Sibyl
Current pruning uses an arbitrary importance threshold that varies by domain and by training run. Boruta-SHAP provides a principled p-value per feature (rejected at p < 0.05), making the pruning reproducible and statistically defensible. It also identifies "tentative" features (borderline) for manual review, which is useful when deciding whether to invest in additional feature engineering.

## Implementation Sketch
```python
from BorutaShap import BorutaShap

selector = BorutaShap(model=xgb_model, importance_measure='shap')
selector.fit(X_train, y_train, n_trials=100)
selected = selector.Subset()  # returns DataFrame of accepted features
```

## Effort: Low
- Drop-in replacement for `_prune_features()` in crypto/nfl/mlb trainers
- New optional dep: `BorutaShap` (add to `sibyl[ml]` extras)
- No changes to model loading or inference path

## Expected Impact
- More principled feature set per domain — removes features that are correlated with importance but not with signal
- NFL: 92 features (after pruning from ~120) may reduce further
- MLB: ~80 features may reduce further
- Natural threshold (p=0.05) vs arbitrary importance cutoff
- "Tentative" category surfaces borderline features for manual review

## Sibyl-Specific Considerations
- NFL has 92 features after pruning from ~120; Boruta-SHAP may further reduce without losing signal
- MLB has ~80 features across 6 sub-extractors; some sub-extractors may contribute mostly noise
- Crypto v6 is already at 36 features — Boruta-SHAP mainly validates the current selection
- SHAP computation is expensive: n_trials=100 adds training overhead; use n_trials=50 for fast iteration
- Code targets: `trainer._prune_features()` in `src/sibyl/domains/crypto/trainer.py`, `src/sibyl/domains/nfl/trainer.py`, `src/sibyl/domains/mlb/trainer.py`
