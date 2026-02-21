# EVT-GPD Tail Risk (Layer 4)

## Summary
`risk_manager.py` has an explicit Layer 4 placeholder for tail risk that is currently unimplemented. EVT-GPD (Extreme Value Theory with Generalized Pareto Distribution) is the gold standard for tail risk estimation in financial systems. It fits a GPD to the tail of P&L losses and computes CVaR (Expected Shortfall), answering: "in the worst 5% of scenarios, how much do we expect to lose?"

## Key Paper
- "Investment Risk Forecasting Using EVT Combined with ML" (2024) — https://arxiv.org/pdf/2504.06984

## Why It Works for Sibyl
The existing risk hierarchy already has a Layer 4 slot reserved for tail risk — this fills it with a principled statistical estimator rather than a heuristic. CVaR is strictly more informative than VaR because it quantifies the expected loss beyond the threshold, not just the threshold itself. Operating at the portfolio level means all 5 domains benefit from a single tail risk gate.

## Implementation Sketch
```python
from scipy.stats import genpareto

class TailRiskEstimator:
    def fit(self, daily_pnl: list[float], threshold_percentile: float = 0.05):
        losses = [-x for x in daily_pnl if x < 0]
        threshold = np.percentile(losses, 100 * (1 - threshold_percentile))
        exceedances = [l - threshold for l in losses if l > threshold]
        self.shape, _, self.scale = genpareto.fit(exceedances, floc=0)
        self.threshold = threshold

    def cvar(self, alpha: float = 0.05) -> float:
        """Expected loss beyond VaR at alpha confidence."""
        var = self.threshold + self.scale / self.shape * ((alpha) ** (-self.shape) - 1)
        return var / (1 - self.shape) + (self.scale - self.shape * self.threshold) / (1 - self.shape)
```

## Effort: Medium
- New file: `src/sibyl/risk/tail_risk.py` (GPD fitting + CVaR calculation)
- Modify `src/sibyl/risk/risk_manager.py` Layer 4 placeholder to call `TailRiskEstimator.cvar()`
- Modify `src/sibyl/monitoring/drawdown_monitor.py` to feed daily P&L to the estimator
- New dep: scipy — already available transitively via scikit-learn, no new install needed

## Expected Impact
- Fills the Layer 4 risk gate with a statistically grounded estimator
- Prevents new positions when portfolio tail risk exceeds a configurable budget (e.g., 5% of bankroll)
- Provides an interpretable risk metric for the performance report (`monitoring/report.py`)
- Reduces catastrophic drawdown risk during adverse regimes

## Sibyl-Specific Considerations
- Requires 30+ days of trading history to fit GPD reliably; before that, fall back to parametric VaR (normal distribution approximation)
- The Layer 4 placeholder in `risk_manager.py` is the correct insertion point — check exact line before implementing
- CVaR gate should reject trades (return False from `check_signal()`) when portfolio-level CVaR exceeds budget, not per-domain
- All domains benefit since the gate operates on portfolio-level P&L, not per-asset P&L
- Daily P&L must be in cents (consistent with Sibyl's monetary convention) — scale threshold accordingly
