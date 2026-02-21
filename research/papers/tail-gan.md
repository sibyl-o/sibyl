# Tail-GAN Stress Scenarios

## Summary
Train a GAN on the tail distribution of observed outcomes to generate synthetic rare-event samples for training data augmentation. The generator learns to produce feature vectors that statistically resemble real tail events (extreme price moves, upset games, black swan macro prints), increasing their representation in training data without naive oversampling or SMOTE. The primary beneficiaries in Sibyl are the economics domain (8-12 events/year, too few for ML) and crypto (extreme moves that are chronically underrepresented).

## Key Paper
- Cont et al. (2023), "Tail-GAN: Learning to Simulate Tail Risk Scenarios"

## Why It Works for Sibyl
The economics domain is currently rule-based precisely because XGBoost cannot train reliably on 8-12 CPI or payroll releases per year. Tail-GAN augmentation could generate enough synthetic tail scenarios to make ML viable for economics, unlocking a fifth ML domain. Crypto already uses XGBoost but extreme moves (FTX-style crashes, ETF approval rallies, 20%+ daily moves) are underrepresented in training data, causing the model to be underconfident on its most profitable signals where edge should be highest.

## Implementation Sketch
```python
import torch
import torch.nn as nn

class TailGAN:
    def __init__(self, feature_dim: int, tail_percentile: float = 0.05):
        self.generator = nn.Sequential(
            nn.Linear(16, 64), nn.LeakyReLU(0.2),
            nn.Linear(64, feature_dim), nn.Tanh()
        )
        self.discriminator = nn.Sequential(
            nn.Linear(feature_dim, 64), nn.LeakyReLU(0.2),
            nn.Linear(64, 1), nn.Sigmoid()
        )
        self.tail_percentile = tail_percentile

    def fit(self, X: np.ndarray, y: np.ndarray):
        # Filter to tail samples only
        tail_mask = np.abs(y - y.mean()) > np.percentile(np.abs(y - y.mean()), 95)
        X_tail = X[tail_mask]
        # Train GAN on tail distribution...

    def generate(self, n_samples: int) -> np.ndarray:
        z = torch.randn(n_samples, 16)
        return self.generator(z).detach().numpy()
```

## Effort: Medium
- GAN training is finicky — requires careful learning rate tuning, gradient penalty for stability
- Validation is non-trivial: use MMD test or classifier two-sample test to verify generated samples are statistically indistinguishable from real tail samples
- New dependency: `torch` (already pulled by TabPFN if that item is implemented first)
- Code targets: `shared/tail_gan.py` (new), `crypto/trainer.py` (augment training set), `economics/model.py` (augment sparse samples)

## Expected Impact
- Economics domain: potentially unlock XGBoost ML (currently rule-based due to sample scarcity)
- Crypto domain: improved confidence on extreme-move predictions (highest-edge signals)
- Better-calibrated tail probabilities — currently the model sees too few tail examples to learn well
- Reduced underconfidence on black-swan events where prediction market mispricings are largest

## Sibyl-Specific Considerations
- Economics is the primary beneficiary and the highest-value target — moving from rule-based to ML could significantly improve edge on CPI/FOMC/payroll contracts
- Crypto benefits for black swan events (FTX-style crashes, regulatory announcements, ETF approvals)
- Sports domains (NFL, MLB, NHL) are less relevant — more data, fewer extreme outcomes, better-sampled tails already
- Validation is critical: generated samples must pass statistical tests before inclusion in training; a failed GAN producing garbage samples would degrade rather than improve accuracy
- Define "tail" carefully per domain: crypto = |daily return| > 2 std devs; economics = surprise > 1.5 std devs vs consensus; NFL = win margin > 21 points
- Consider conditional GAN (cGAN) variant that conditions on domain context (e.g., generate tail samples for "high-uncertainty" crypto regimes specifically)
- Augmentation ratio matters: too many synthetic samples dilutes real signal; start with 20% synthetic augmentation and validate via temporal CV
