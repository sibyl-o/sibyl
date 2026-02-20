# Meta-Labeling (Secondary Profitability Classifier)

## Summary

Train a second XGBoost that predicts whether the primary model's signal will be profitable.
Existing `_compute_meta_prob()` in directional.py has the scaffold; this fills it with a
trained classifier.

## Key Papers

- Lopez de Prado, M. (2018), "Advances in Financial Machine Learning", Ch. 3: Meta-Labeling
- Nguyen Hung, T. (2024), "Meta-labeling for Cryptocurrency Trading"

## How Meta-Labeling Works

1. **Primary model** generates directional signal (YES/NO)
2. **Meta-model** receives: signal + context features → predicts P(signal is profitable)
3. **Sizing**: bet size ∝ meta-model confidence (replaces fixed Kelly fraction)

The primary model determines DIRECTION. The meta-model determines SIZE.
This separation lets you tune each independently.

## Features for Meta-Model

From existing system state (no new data needed):

| Feature | Source | Description |
|---------|--------|-------------|
| `model_confidence` | prediction.confidence | Primary model probability |
| `ensemble_std` | deep-ensemble | Model disagreement |
| `vol_regime` | feature extractor | Current volatility regime (0/1/2) |
| `tte_hours` | contract metadata | Time to expiration |
| `recent_accuracy_20` | signal registry | Rolling 20-prediction accuracy |
| `recent_accuracy_50` | signal registry | Rolling 50-prediction accuracy |
| `bid_ask_spread` | order book | Market liquidity |
| `edge_magnitude` | model_prob - market_price | Size of estimated edge |
| `hour_of_day` | timestamp | Circadian liquidity patterns |
| `day_of_week` | timestamp | Weekly seasonality |

## Training Data Generation

Bootstrap from crypto backtest:
```python
# backtest.py :: generate_meta_labels()
for trade in backtest_results:
    meta_features = extract_meta_features(trade)
    meta_label = 1 if trade.pnl > 0 else 0  # Binary: was this profitable?
    meta_samples.append((meta_features, meta_label))
```

## Implementation Sketch

```python
# trading/meta_labeler.py
class MetaLabeler:
    def __init__(self, model_path: Path | None = None):
        self._model = None
        if model_path and model_path.exists():
            self._model = xgb.Booster()
            self._model.load_model(str(model_path / "meta_model.json"))

    def predict_profitability(self, features: dict) -> float:
        """Predict P(trade is profitable) given context features."""
        if self._model is None:
            return 0.5  # No meta-model → neutral
        dmatrix = xgb.DMatrix(pd.DataFrame([features]))
        return float(self._model.predict(dmatrix)[0])
```

## Effort: Medium

- Need trade outcome history (from paper trading or backtest)
- Need ~500+ labeled trades for reliable meta-model
- Current paper trading hasn't accumulated enough data yet
- Can bootstrap from backtest results

## Expected Impact

- Literature reports 30-40% reduction in losing trades
- Net P&L improvement of 15-25% by filtering low-quality signals
- Most impact on "uncertain" predictions where primary model barely clears threshold

## Sibyl-Specific Considerations

- `_compute_meta_prob()` already exists in `DirectionalStrategy` — returns 1.0 (no-op)
- `Signal.metadata` carries model context (spot, strike, vol, tte, top_features)
- `_signal_registry` maps contract_id → prediction data — useful for tracking outcomes
- Settlement logging (`TradeLogger.log_settlement()`) provides the training signal
- Meta-model should be retrained frequently (every 100 settlements) as market conditions change
- Chicken-and-egg: need trades to train meta-model, but meta-model improves trades
  → Solution: start with backtest data, then online-update with live outcomes
