# Baker-McHale Kelly Shrinkage

## Summary

Replace fixed `kelly_fraction_cap = 0.25` (quarter-Kelly) with principled data-driven
shrinkage that adapts to estimation uncertainty.

## Key Paper

- Baker, R.D. & McHale, I.G. (2013), "Optimal Betting Under Parameter Uncertainty",
  Decision Analysis 10(3), 187-199

## Core Formula

Standard Kelly: `f* = (p * b - q) / b` where p=win prob, q=1-p, b=decimal odds-1

Baker-McHale correction:
```
f_shrunk = f* * max(0, 1 - 1/(n * edge^2))
```

Where:
- `n` = effective sample size (proxy: inverse ensemble variance, or calibration sample count)
- `edge` = `p_model - p_market` (the estimated edge)

When edge is small or n is small, shrinkage approaches 1.0 → f_shrunk → 0.
When edge is large AND n is large, shrinkage approaches 0.0 → f_shrunk → f*.

## Why It's Better Than Quarter-Kelly

Quarter-Kelly (`f*/4`) is a blunt instrument:
- Undersizes when model is confident with large sample → leaves money on table
- Still oversizes when model is uncertain with tiny edge → loses on variance

Baker-McHale scales smoothly:
- High confidence + large edge → full Kelly (or close)
- Low confidence + small edge → near-zero sizing
- This naturally adapts to market conditions without manual tuning

## Implementation Sketch

```python
# directional.py :: _compute_quantity()
def _apply_kelly_shrinkage(self, kelly_frac: float, edge: float, uncertainty: float) -> float:
    """Apply Baker-McHale shrinkage based on estimation uncertainty."""
    if edge == 0 or uncertainty <= 0:
        return 0.0

    # n proxy: inverse of ensemble variance (high variance → small n → more shrinkage)
    # If no ensemble, use calibration sample count as n
    n_effective = 1.0 / max(uncertainty, 1e-6)

    shrinkage = max(0.0, 1.0 - 1.0 / (n_effective * edge**2))
    return kelly_frac * shrinkage
```

## Effort: Low

- ~20 lines added to `_compute_quantity()` in directional.py
- No new dependencies
- Can use ensemble std (from deep-ensemble) OR a fixed n from training set size

## Expected Impact

- 10-25% improvement in compound growth rate vs quarter-Kelly
- Automatic position sizing reduction during uncertain periods
- Synergizes with deep-ensemble (ensemble std → n_effective)

## Sibyl-Specific Considerations

- Current `kelly_fraction_cap = 0.25` can remain as a hard ceiling
- Baker-McHale shrinkage sits INSIDE the cap: `min(f_shrunk, cap)`
- For NFL domain: n could be calibration set size (272 games for v4)
- For crypto: ensemble variance from deep-ensemble is the natural n proxy
- Edge = `abs(model_prob - market_price/100)` — already computed in `_compute_quantity()`
