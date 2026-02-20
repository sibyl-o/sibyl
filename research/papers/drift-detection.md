# ADWIN Drift Detection + Warm-Start Retraining

## Summary

Monitor prediction error stream via ADWIN (Adaptive Windowing); trigger automated
warm-start retrain when concept drift is detected.

## Key Papers

- Bifet, A. & Gavalda, R. (2007), "Learning from Time-Changing Data with Adaptive Windowing"
- LEAF (IJCAI 2025), "Learning and Adaptation Framework for Concept Drift"

## How ADWIN Works

1. Maintains a variable-length window of recent prediction errors
2. At each new observation, tests whether the mean of any sub-window differs significantly
3. When drift detected: truncates window to most recent consistent sub-window
4. Alarm triggers retraining with recent data

Key property: no hyperparameters to tune (adaptive window size), statistical guarantee
on false positive rate.

## Why It Matters for Crypto

Crypto exhibits strong concept drift:
- Regime transitions (bull → bear → crab) change feature-outcome relationships
- Correlation breakdowns (DeFi summer, Luna crash, FTX)
- Regulatory events shift market structure
- Static model trained on 2020-2024 data degrades as 2025 market structure differs

Settlement outcome tracking already exists (`TradeLogger.log_settlement()`) — we have
the error stream; we just need to monitor it.

## Implementation Sketch

```python
# monitoring/drift_detector.py
from river.drift import ADWIN

class DriftDetector:
    """ADWIN-based concept drift detector for prediction quality."""

    def __init__(self, delta: float = 0.002):
        self._adwin = ADWIN(delta=delta)
        self._alarm_count = 0
        self._last_alarm_at: datetime | None = None

    def update(self, prediction_error: float) -> bool:
        """Feed a new prediction error. Returns True if drift detected."""
        self._adwin.update(prediction_error)
        if self._adwin.drift_detected:
            self._alarm_count += 1
            self._last_alarm_at = datetime.now(UTC)
            return True
        return False

    @property
    def estimation(self) -> float:
        """Current estimated mean error."""
        return self._adwin.estimation

    @property
    def window_size(self) -> int:
        """Current adaptive window size."""
        return self._adwin.width
```

## Warm-Start Retraining

When drift alarm fires:
1. Snapshot current model as fallback
2. Retrain on recent data window (e.g., last 6 months) with warm_start from current model
3. Validate on held-out recent data
4. If new model is better → swap; else keep current

XGBoost supports `xgb_model` parameter for warm-starting from existing model.

## Effort: Medium

- New dep: `river` (lightweight, pure Python, well-maintained)
- Operational challenge: automated retraining needs guard rails (max retrain frequency, validation gate)
- Need to decide: retrain in-process (blocks trading) or background (async)

## Expected Impact

- Prevents slow model degradation between manual retraining sessions
- Catches regime shifts 2-5 days faster than periodic (monthly) retraining
- Net: 5-15% improvement in rolling accuracy

## Sibyl-Specific Considerations

- `TradeLogger.log_settlement()` already emits `predicted_prob` vs `actual_outcome`
- Prediction error = Brier score per prediction: `(predicted - actual)^2`
- ADWIN delta=0.002 gives ~1 false alarm per 500 observations (conservative)
- Retraining frequency cap: max once per week to prevent thrashing
- Warm-start retraining preserves existing tree structure → faster convergence
- crypto trainer `_generate_samples()` already supports date filtering for recent data
- Alert manager (`alert_manager.py`) can notify when drift alarm fires
- Only crypto domain needs this initially; NFL has clear seasonal boundaries
