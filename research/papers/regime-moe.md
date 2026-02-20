# Mixture of Experts (Regime-Conditional Models)

## Summary

Train separate XGBoost models per market regime (low-vol, high-vol, event-driven);
a gating network routes predictions to the appropriate expert.

## Key Papers

- "Adaptive Market Intelligence: MoE Framework for Financial Prediction" (2025)
- Verma, S. et al. (2025), "Hidden Markov Models with RL for Regime Detection"
- Jacobs, R. et al. (1991), "Adaptive Mixtures of Local Experts" (original MoE paper)

## Why One Model Isn't Enough

Different market regimes have fundamentally different feature-outcome relationships:

| Regime | Key Features | Behavior |
|--------|-------------|----------|
| Low-vol trending | Momentum, SMA cross | Strong trend-following signals |
| High-vol choppy | Vol regime, IBS, skewness | Mean-reversion dominates |
| Event-driven | FOMC/CPI calendar, macro | Calendar features dominate |

A single XGBoost tries to average across these regimes → suboptimal in all of them.

## Architecture

```
Features → Gating Network → P(regime_k | features)
                    ↓
              [Expert_1, Expert_2, Expert_3]
                    ↓
    Final prediction = Σ P(regime_k) * Expert_k(features)
```

### Gating Options

1. **HMM** (Hidden Markov Model): Uses vol, returns, correlation as observable states;
   infers latent regime. Principled but requires `hmmlearn` dep.

2. **Simple threshold**: vol < 20th percentile → low-vol expert; vol > 80th → high-vol;
   FOMC/CPI week → event expert. No additional dep but less adaptive.

3. **Learned gating**: Small logistic regression on vol features → regime probabilities.
   No additional dep, more adaptive than thresholds.

## Implementation Sketch

```python
# domains/crypto/moe_model.py
class MoECryptoModel:
    def __init__(self, experts_dir: Path):
        self._experts = {
            "low_vol": load_expert(experts_dir / "low_vol"),
            "high_vol": load_expert(experts_dir / "high_vol"),
            "event": load_expert(experts_dir / "event"),
        }
        self._gating = load_gating(experts_dir / "gating.joblib")

    def predict(self, features: dict, context: dict) -> Prediction:
        regime_probs = self._gating.predict_proba(gating_features(features))
        expert_preds = {k: e.predict(features) for k, e in self._experts.items()}

        # Weighted combination
        final_prob = sum(
            regime_probs[k] * expert_preds[k].probability
            for k in self._experts
        )
        return Prediction(probability=final_prob, ...)
```

## Training

1. **Regime labeling**: Use vol quintiles + calendar features to assign regime labels
2. **Per-regime training**: Filter training data by regime, train separate XGBoost per regime
3. **Gating training**: Train logistic regression on regime features → regime labels
4. **Ensemble validation**: Validate MoE output on held-out temporal data

## Effort: Medium

- 3 expert models × training time (but each on subset → similar total time)
- Gating network is lightweight
- New file: `moe_model.py` (~200 lines)
- Modify trainer to support regime-filtered training

## Expected Impact

- Literature: 33% MSE improvement for volatile assets
- Most impact during regime transitions (where single model struggles most)
- Net: 3-8% AUC improvement, larger improvement in tail accuracy

## Sibyl-Specific Considerations

- `vol_regime` feature already exists (0/1/2 categorical) → natural regime label
- FOMC/CPI calendar features flag event-driven periods
- v6 model already uses regime features → MoE makes the regime adaptation explicit
- Crypto-only initially; NFL doesn't have clear vol regimes (seasonal is different)
- Risk: overfitting per-regime models on smaller data subsets → need regularization
- Soft gating (weighted combination) is more robust than hard routing
