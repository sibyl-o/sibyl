# Kelly for Bounded [0,1] Markets

## Summary

Standard Kelly criterion assumes unbounded returns (bet on a coin flip, win 2× or lose 1×).
Prediction markets are bounded: a contract pays exactly $1 or $0, making the correct formulation a KL-divergence between the model's distribution and the market's implied distribution.
Meister (2024) derives the closed-form solution and shows that standard Kelly overestimates optimal bet size near probability extremes.

## Key Paper

- Meister (2024), "Application of Kelly Criterion to Prediction Markets" — https://arxiv.org/abs/2412.14144
- Derives the bounded-market Kelly formula from first principles using information theory

## Why It Works for Sibyl

Kalshi contracts pay exactly $1 or $0 — the exact bounded market structure this paper addresses.
Current `DirectionalStrategy._compute_quantity()` uses `edge / odds` which is a continuous-return approximation that diverges near p=0 and p=1.
The bounded formula naturally compresses bet size at extremes where the approximation error is largest and where miscalibration risk is highest.

## Implementation Sketch

```python
# trading/strategies/directional.py
import math

def _bounded_kelly(self, model_prob: float, market_prob: float) -> float:
    """Kelly fraction for bounded [0,1] prediction market contracts."""
    p = max(1e-6, min(1 - 1e-6, model_prob))   # model probability
    q = max(1e-6, min(1 - 1e-6, market_prob))   # market implied probability
    # KL-divergence formulation: f* = KL(p || q) / log(1/q) for YES side
    kl = p * math.log(p / q) + (1 - p) * math.log((1 - p) / (1 - q))
    normalizer = math.log(1 / q)
    return kl / normalizer if normalizer > 1e-9 else 0.0
```

## Effort: Low

- Single function replacement in `DirectionalStrategy._compute_quantity()`
- No new dependencies — `math.log` only
- Formula requires clipping inputs to (0, 1) to avoid log(0); already needed for current code

## Expected Impact

- Largest improvement near probability extremes (p < 0.15 or p > 0.85) where current formula overestimates
- Reduces position sizing errors that cause oversized losses on near-certain contracts that resolve wrong
- Conservative sizing near extremes also reduces exposure to adversarial market makers who set tight spreads at extremes

## Sibyl-Specific Considerations

- Complements Baker-McHale shrinkage (separate research item) — bounded-kelly corrects for market structure, shrinkage corrects for parameter uncertainty; both are P1 quick wins
- `DirectionalStrategy` is domain-agnostic — one change benefits NFL, crypto, economics, MLB, and NHL simultaneously
- The formula returns a fraction of bankroll; multiply by `self.config.max_position_size` as currently done
- Paper trading uses the same strategy class — can validate behavior immediately without live risk
- Add a unit test: verify `_bounded_kelly(0.6, 0.5)` < `_bounded_kelly(0.9, 0.5)` / appropriate scaling
