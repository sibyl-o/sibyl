# Temporal Fusion Transformer (Ensemble Member)

## Summary

Add a Temporal Fusion Transformer (TFT) as a second model alongside XGBoost for crypto.
TFT captures sequential dependencies that flat tabular features miss.

## Key Paper

- Lim, B. et al. (2021), "Temporal Fusion Transformers for Interpretable Multi-horizon
  Time Series Forecasting", International Journal of Forecasting

## Why TFT Complements XGBoost

XGBoost operates on a flat feature vector — it sees "SMA_cross = 1, vol_regime = 2,
return_5d = -0.03" but NOT the sequence of how those features evolved over the last 20 bars.

TFT adds:
- **Variable selection**: learns which features matter per time step
- **Temporal attention**: focuses on specific past time steps (e.g., "the bar where regime changed")
- **Known future inputs**: can incorporate FOMC dates as known future events
- **Interpretable**: attention weights show which past periods and features drove the prediction

## Architecture

```
Input Sequence (20 bars × 56 features)
         ↓
  Variable Selection Network
         ↓
  LSTM Encoder → LSTM Decoder
         ↓
  Multi-Head Attention (over past)
         ↓
  Quantile Output → P(price > strike)
```

## Implementation Sketch

```python
# domains/crypto/tft_model.py
import torch
from pytorch_forecasting import TemporalFusionTransformer

class TFTCryptoModel:
    def __init__(self, checkpoint_path: Path):
        self._model = TemporalFusionTransformer.load_from_checkpoint(checkpoint_path)
        self._model.eval()

    def predict(self, sequence: pd.DataFrame, context: dict) -> float:
        """Predict binary outcome from feature sequence."""
        dataset = self._prepare_dataset(sequence)
        with torch.no_grad():
            output = self._model.predict(dataset)
        return float(output.squeeze())
```

## Training Considerations

- **Sequence length**: 20-50 bars (daily OHLCV) per sample
- **Data**: Need to restructure from tabular (1 row per prediction) to sequential (20 rows per prediction)
- **Hardware**: GPU beneficial but not required; CPU training on ~50K sequences takes ~2-4 hours
- **Hyperparameters**: hidden_size=32, attention_heads=4, dropout=0.1, learning_rate=1e-3

## Effort: High

- New deps: `torch`, `pytorch-lightning`, `pytorch-forecasting`
- Adds ~500MB to install (PyTorch)
- New training loop (different from XGBoost sklearn-compatible API)
- Sequence dataset construction is non-trivial
- GPU beneficial for reasonable training time

## Expected Impact

- Literature: 10-15% AUC improvement on crypto time series
- Most impact on trend-following signals (temporal patterns)
- Less impact on event-driven signals (FOMC surprise → TFT can't predict surprise direction)
- Ensemble XGB + TFT should be more robust than either alone

## Sibyl-Specific Considerations

- Crypto data is already in sequential format (parquet with OHLCV bars)
- 56 features per bar → manageable input dimension for TFT
- `CryptoPriceService` provides rolling OHLCV → sequence construction is straightforward
- Ensemble strategy: simple average of XGB + TFT probabilities (weighted by validation AUC)
- Inference: TFT predict is ~10-50ms (vs <1ms for XGB) → still fast enough for 60s poll cycle
- Memory: TFT model in memory is ~50-100MB (vs ~1MB for XGB)
- GPU not available on production mini PC → must work on CPU
- Optional dep group: `[tft]` in pyproject.toml
- Phase 4 because: high effort, high dep overhead, uncertain marginal improvement over stacking
