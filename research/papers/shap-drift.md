# SHAP-Based Feature Drift Monitoring

## Summary
Track SHAP value distributions over sliding windows and apply a Kolmogorov-Smirnov test to detect when a feature's contribution to predictions has shifted significantly. Unlike raw feature distribution monitoring, SHAP drift detects changes in how the model uses features, not just changes in feature values — making it far more actionable. When a SHAP distribution drifts (KS test p < 0.01), you know exactly which feature changed and in which direction.

## Key Paper
- "SHAP-Guided Feature Pruning" (2024)
- "Feature Selection: SHAP vs Importance-Based" (2024)

## Why It Works for Sibyl
Current monitoring tracks prediction accuracy via calibration analysis, but gives no signal about WHY accuracy is changing or whether it is about to change. SHAP drift monitoring closes this gap: if crypto's volatility features suddenly show different SHAP distributions, it indicates a volatility regime change that will soon degrade model accuracy, providing an early warning before calibration curves diverge. This complements the autoencoder OOD detector — the autoencoder detects that something is different, SHAP monitoring tells you specifically which feature caused it and how its influence changed.

## Implementation Sketch
```python
import shap
from scipy.stats import ks_2samp

class SHAPMonitor:
    def __init__(self, model, reference_shap: np.ndarray, feature_names: list[str]):
        self.explainer = shap.TreeExplainer(model)
        self.reference = reference_shap  # SHAP values from training data
        self.feature_names = feature_names

    def check_drift(self, X_recent: np.ndarray, alpha: float = 0.01) -> list[str]:
        """Returns list of drifted feature names."""
        current_shap = self.explainer.shap_values(X_recent)
        drifted = []
        for i, name in enumerate(self.feature_names):
            stat, p = ks_2samp(self.reference[:, i], current_shap[:, i])
            if p < alpha:
                drifted.append(name)
        return drifted
```

## Effort: Medium
- SHAP computation on each check takes ~100ms for XGBoost with 100 samples (TreeExplainer is fast)
- Needs reference window management: save training SHAP values as `.npy` alongside model artifacts
- Run drift check weekly, not per-trade — acceptable latency
- New dependency: `shap`
- Code targets: `shap_monitor.py` (new file in `monitoring/`), `alert_manager.py` (alert on drift detection)

## Expected Impact
- Earlier detection of model degradation before accuracy metrics confirm it
- Actionable drift reports: "feature X drifted in direction Y" vs autoencoder's "something changed"
- Enables targeted feature investigation rather than full model retraining
- Reduces time between regime change and trading system response

## Sibyl-Specific Considerations
- `shap.TreeExplainer` is fast for XGBoost (~100ms for 100 samples) — no inference overhead concern
- Reference SHAP values should be saved during training and stored alongside model artifacts in `models/crypto_v6/` etc.
- Alert message should include: feature name, old mean SHAP, new mean SHAP, direction of shift, and KS statistic
- Complements the autoencoder-drift item (P1 in research registry): AE detects distributional shift in feature space, SHAP monitoring detects shift in how the model interprets features — both signals together are stronger than either alone
- Crypto domain is highest priority (most time-sensitive, 36 well-defined features, frequent regime changes)
- NFL/MLB/NHL: run drift checks at season boundary, not weekly (games are episodic, not continuous)
- Store sliding window of recent SHAP values (e.g., last 30 days) as a circular buffer to avoid unbounded memory growth
