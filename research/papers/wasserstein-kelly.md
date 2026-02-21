# Distributionally Robust Kelly (Wasserstein)

## Summary
Standard Kelly assumes the true probability distribution is known exactly. DRO-Kelly considers all distributions within a Wasserstein ball around the empirical distribution. The radius of the ball controls conservatism — larger ball = more uncertain = smaller bets. Principled replacement for ad-hoc kelly_fraction_cap.

## Key Paper
- Sun & Zou (2025), "Data-driven distributionally robust Kelly portfolio optimization" — JUSTC

## Why It Works for Sibyl
Current system uses `kelly_fraction_cap = 0.25` which is arbitrary. Wasserstein-Kelly automatically adjusts: when model is confident (tight Wasserstein ball), bet size approaches standard Kelly. When uncertain (wide ball), bet size shrinks — no manual cap needed.

## Implementation Sketch
```python
import cvxpy as cp

def wasserstein_kelly(p_hat: float, price: float, radius: float) -> float:
    """DRO Kelly with Wasserstein ambiguity set.

    p_hat: estimated probability
    price: market price (implied prob)
    radius: Wasserstein ball radius (uncertainty)
    """
    f = cp.Variable()
    # Worst-case expected log-wealth over Wasserstein ball
    worst_case = cp.Minimize(
        p_hat * cp.log(1 + f * (1/price - 1)) +
        (1 - p_hat) * cp.log(1 - f) -
        radius * cp.norm(f, 1)
    )
    prob = cp.Problem(worst_case, [f >= 0, f <= 1])
    prob.solve()
    return f.value
```

## Effort: Medium
- Requires cvxpy for convex optimization
- New optional dep: `cvxpy`
- Update `src/sibyl/trading/directional.py` `_compute_quantity()` to use Wasserstein Kelly
- Radius estimation ties into ensemble disagreement or conformal prediction width

## Expected Impact
- Replaces arbitrary `kelly_fraction_cap = 0.25` with principled, per-signal sizing
- Automatically sets higher effective cap for crypto (high AUC) vs NFL (lower AUC)
- Creates natural pipeline: ensemble uncertainty → Wasserstein radius → Kelly fraction

## Sibyl-Specific Considerations
- The Wasserstein radius can be estimated from ensemble disagreement (deep-ensemble std) or from conformal interval width (conformal-prediction)
- Currently `kelly_fraction_cap` is 0.25 for all domains — DRO-Kelly would set different effective caps per domain based on model quality
- Crypto AUC 0.893 → tight ball → approaches full Kelly; NFL AUC 0.677 → wider ball → conservative sizing
- If cvxpy is not available, a closed-form approximation exists: `f_dro ≈ f_kelly * (1 - radius / edge)` where edge = p_hat - price
