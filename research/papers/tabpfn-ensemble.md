# TabPFN v2 Ensemble Member

## Summary
TabPFN is a pre-trained transformer for tabular data that requires no hyperparameter tuning and excels on small datasets (<10K samples). It was shown in Nature to match or beat XGBoost on datasets of the size Sibyl uses, with zero tuning overhead. As an ensemble member, it provides a fundamentally different inductive bias (attention vs gradient boosting) that can reduce ensemble correlation and improve calibration.

## Key Paper
- Hollmann et al. (2025), "Accurate predictions on small data with a tabular foundation model" — Nature

## Why It Works for Sibyl
NFL has ~500 games/season and crypto has ~900 daily samples — both squarely in the small-data regime where TabPFN's Nature benchmark results show the largest advantage over XGBoost. The model's built-in uncertainty estimates (via 16-ensemble configurations) complement Sibyl's Platt calibration and provide a second, independent probability estimate. As an ensemble member, TabPFN's attention-based inductive bias is structurally different from XGBoost's gradient boosting, reducing inter-model correlation and improving ensemble diversity.

## Implementation Sketch
```python
from tabpfn import TabPFNClassifier

tabpfn = TabPFNClassifier(device='cpu', N_ensemble_configurations=16)
tabpfn.fit(X_train, y_train)
probs = tabpfn.predict_proba(X_test)[:, 1]

# Ensemble with XGBoost — weight by validation log-loss
final_prob = 0.6 * xgb_prob + 0.4 * tabpfn_prob
```

## Effort: Medium
- Installation can be tricky (pulls torch as a dependency)
- Inference is slow (~1s per batch), acceptable for Sibyl's 60-second poll cycle
- No hyperparameter tuning required — drop-in fit/predict
- Code targets: `crypto/model.py` (add TabPFN inference), `crypto/trainer.py` (fit TabPFN alongside XGBoost)

## Expected Impact
- Reduced ensemble variance on small-data domains (NFL, crypto)
- Independent uncertainty estimate to complement Platt calibration
- Potential AUC improvement of 0.01-0.03 based on Nature benchmark results on similar dataset sizes
- More robust predictions during regime changes (attention sees global context XGBoost misses)

## Sibyl-Specific Considerations
- TabPFN v2 supports up to 10K training samples and 500 features — both within Sibyl's range
- NFL is the best candidate domain (smallest dataset, most likely to benefit from TabPFN's small-data strength)
- Crypto with 36 features and ~900 samples is also ideal; both fit TabPFN's design envelope
- MLB with ~2400 games/year may be too large for TabPFN's maximum benefit region
- The 16-ensemble configuration provides built-in uncertainty that can feed directly into Sibyl's edge calculation
- New optional dependency: `sibyl[tabpfn]` = tabpfn (pulls torch ~2GB) — keep optional to avoid bloating base install
