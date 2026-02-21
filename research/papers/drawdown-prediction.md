# ML Proactive Drawdown Prediction

## Summary
Train a classifier on rolling P&L features to predict upcoming drawdowns before they materialize, enabling proactive position reduction rather than reactive kill-switch triggering. Features include recent win rate, P&L volatility, streak length, time-of-day, and current exposure level. Even a mediocre predictor (60% accuracy) reduces max drawdown by acting earlier in the loss sequence.

## Key Paper
- "CVaR-Based Risk Parity with ML" (2025)
- "Predicting Market Troughs" (2025)

## Why It Works for Sibyl
The current kill switch triggers only after a drawdown threshold is breached — by definition, the damage is already done. A proactive predictor trained on P&L trajectory features can recognize precursor patterns (elevated volatility, losing streaks, regime changes) before the threshold is hit, allowing graceful exposure reduction. Operating on portfolio-level P&L makes this domain-agnostic: it works identically regardless of whether the losses come from crypto, NFL, or MLB contracts.

## Implementation Sketch
```python
class DrawdownPredictor:
    def __init__(self):
        self.model = XGBClassifier(n_estimators=50, max_depth=3)

    def extract_features(self, pnl_history: list[float]) -> dict:
        recent = pnl_history[-20:]
        return {
            'win_rate_20': sum(1 for x in recent if x > 0) / len(recent),
            'pnl_vol': np.std(recent),
            'losing_streak': self._current_streak(recent),
            'cumulative_pnl': sum(recent),
            'exposure_ratio': self._current_exposure(),
        }

    def predict_drawdown(self, pnl_history: list[float]) -> float:
        """Returns probability of drawdown in next N trades."""
        features = self.extract_features(pnl_history)
        return self.model.predict_proba([list(features.values())])[0, 1]
```

## Effort: Medium
- Requires 3-6 months of trading history to train — cannot deploy on day 1
- Paper trading history can substitute for live history during early stages
- No new dependencies (XGBoost already in Sibyl)
- Code targets: `drawdown_predictor.py` (new file in `risk/`), `kill_switch.py` (add proactive trigger hook)

## Expected Impact
- Reduction in max drawdown depth (earlier intervention = shallower troughs)
- Fewer full kill-switch events (proactive reduction avoids the threshold)
- Improved Sharpe ratio via smoother equity curve
- Portfolio-level benefit: all domains (NFL, crypto, MLB, NHL) benefit simultaneously

## Sibyl-Specific Considerations
- Requires accumulated trade history — bootstrap from paper trading before live deployment
- Current `KillSwitch` has `max_daily_loss` and `max_total_loss` thresholds; predictor adds a third signal: `predicted_drawdown_probability`
- Use conservative thresholds: reduce exposure 50% when P(drawdown) > 0.7, full kill only if P(drawdown) > 0.9
- Retrain predictor monthly on rolling 6-month window to adapt to changing strategy performance
- Label construction: define "drawdown event" as >3% portfolio loss in next 20 trades — tune threshold to balance precision/recall
- All domains benefit since the predictor operates on aggregate P&L, not domain-specific signals
