# Bayesian Kelly (Interval Integration)

## Summary

Replace point-estimate Kelly with integration over the probability interval from
Venn-ABERS + conformal prediction. Automatically shrinks when uncertain.

## Key Paper

- Meister, M. (2024), "Application of Kelly Criterion to Prediction Markets", arXiv:2412.02944
- Reports 15-30% improvement in compound growth rate over point-estimate Kelly

## Core Idea

Point-estimate Kelly: `f* = (p * b - q) / b` with p = model probability

Bayesian Kelly: `f* = E_posterior[kelly(p)] = integral of kelly(p) * posterior(p) dp`

When the posterior is tight (confident), this ≈ point-estimate Kelly.
When the posterior is wide (uncertain), the integral naturally shrinks because
Kelly is concave and Jensen's inequality applies: `E[kelly(p)] < kelly(E[p])`.

## Implementation Sketch

```python
import numpy as np

def bayesian_kelly(p_lower: float, p_upper: float, market_price: float, n_points: int = 50) -> float:
    """Compute Kelly by integrating over probability interval.

    Assumes uniform posterior over [p_lower, p_upper] (from conformal interval).
    For Beta posterior: use Beta(a, b) pdf instead of uniform.
    """
    if p_lower >= p_upper:
        return standard_kelly(p_lower, market_price)

    # Discretize interval
    probs = np.linspace(p_lower, p_upper, n_points)
    dp = (p_upper - p_lower) / (n_points - 1)

    # Kelly for YES bet at each probability
    b = (100 - market_price) / market_price  # decimal odds - 1
    kellys = np.array([(p * b - (1 - p)) / b for p in probs])
    kellys = np.maximum(kellys, 0)  # No negative Kelly (no bet)

    # Integrate (trapezoidal)
    integrated = np.trapz(kellys, probs) / (p_upper - p_lower)
    return float(integrated)
```

## Why Better Than Quarter-Kelly

| Scenario | Quarter-Kelly | Bayesian Kelly |
|----------|--------------|----------------|
| Confident + large edge | 25% of optimal | ~80% of optimal |
| Uncertain + small edge | 25% of optimal | ~5% of optimal |
| Uncertain + large edge | 25% of optimal | ~40% of optimal |
| Confident + small edge | 25% of optimal | ~20% of optimal |

Quarter-Kelly treats all predictions identically. Bayesian Kelly automatically
adapts sizing to the actual uncertainty of each prediction.

## Effort: Medium

- Requires probability intervals from Venn-ABERS (2.1) and/or conformal prediction (2.2)
- ~30 lines of numerical integration (numpy trapz, no external dep)
- Need to wire interval through prediction → strategy pipeline

## Expected Impact

- 15-30% improvement in compound growth rate (per Meister 2024)
- Fewer blowup events (uncertain predictions get small bets)
- Better capital efficiency (confident predictions get larger bets)

## Sibyl-Specific Considerations

- Current pipeline: model returns `Prediction(probability, confidence)` → strategy computes Kelly
- Need to extend `Prediction` to carry interval: `Prediction(probability, confidence, p_lower, p_upper)`
- `_compute_quantity()` in `DirectionalStrategy` is the integration point
- Baker-McHale shrinkage (1.3) is a simpler approximation; Bayesian Kelly subsumes it
- Could start with Baker-McHale as Phase 1 quick win, then upgrade to full Bayesian Kelly in Phase 2
- NFL domain: smaller calibration set → wider intervals → more conservative → probably correct behavior
