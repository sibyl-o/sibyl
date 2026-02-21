# Autoencoder OOD Detection

## Summary
Train a small autoencoder on feature vectors from training data. At inference, if reconstruction error exceeds threshold, the sample is out-of-distribution (OOD). Catches model staleness before it causes losses.

## Key Paper
- "Concept Drift Detection Based on DNNs and Autoencoders" (2025) — https://www.mdpi.com/2076-3417/15/6/3056

## Why It Works for Sibyl
Current `feature_health.py` checks for null/missing values. Autoencoder OOD catches a harder problem: features are present but their distribution has shifted (e.g., volatility regime change in crypto, new team composition in NFL). Complements ADWIN (drift-detection) which monitors prediction error — AE monitors input distribution.

## Implementation Sketch
```python
import torch
import torch.nn as nn

class OODDetector:
    def __init__(self, input_dim: int, latent_dim: int = 8):
        self.encoder = nn.Sequential(nn.Linear(input_dim, 32), nn.ReLU(), nn.Linear(32, latent_dim))
        self.decoder = nn.Sequential(nn.Linear(latent_dim, 32), nn.ReLU(), nn.Linear(32, input_dim))
        self.threshold = None

    def fit(self, X_train: np.ndarray, percentile: float = 95):
        # Train autoencoder, set threshold at percentile of training reconstruction errors
        errors = self._reconstruction_error(X_train)
        self.threshold = np.percentile(errors, percentile)

    def is_ood(self, x: np.ndarray) -> bool:
        return self._reconstruction_error(x) > self.threshold
```

## Effort: Medium
- Small AE per domain, threshold tuning required
- New file: `src/sibyl/risk/ood_detector.py`
- Extend `src/sibyl/risk/feature_health.py` with OOD check
- Optional new dep: `torch` (only if using neural AE; could use sklearn PCA-based approach instead)

## Expected Impact
- Catches distribution shift before prediction error materializes (proactive vs reactive)
- Reduces position sizing automatically on OOD inputs via risk manager integration
- Particularly valuable for crypto domain during high-volatility regime transitions

## Sibyl-Specific Considerations
- Can use PCA-based reconstruction instead of neural AE to avoid torch dependency
- NFL: 92 features → latent 8-16; Crypto: 36 features → latent 4-8
- The OOD check feeds into risk manager — OOD samples get reduced Kelly sizing, not rejected outright
- Train AE during model training on same data (fold into `MLBModelTrainer`/`NFLTrainer`/`CryptoTrainer`)
