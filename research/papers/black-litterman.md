# Cross-Domain Capital Allocation (Black-Litterman)

## Summary
Treat domain model predictions as "views" with varying confidence. Combine with equilibrium prior (equal weight) using Bayesian update. Output: optimal capital allocation per domain.

## Key Paper
- Black & Litterman (1992), "Global Portfolio Optimization"

## Why It Works for Sibyl
Sibyl runs 5 domains with vastly different signal quality (crypto AUC 0.893 vs NFL AUC 0.677). Currently, capital allocation is manual/fixed. BL provides theoretically correct allocation that accounts for signal quality AND cross-domain correlation.

## Implementation Sketch
```python
class BlackLittermanAllocator:
    def __init__(self, tau: float = 0.05):
        self.tau = tau

    def allocate(self, equilibrium_weights, views, view_confidence, covariance):
        """
        views: dict[domain, expected_return]  # from model predictions
        view_confidence: dict[domain, float]  # from model AUC/Brier
        """
        P = np.eye(len(views))  # pick matrix
        Q = np.array(list(views.values()))
        omega = np.diag([1/c for c in view_confidence.values()])
        sigma = covariance
        pi = equilibrium_weights  # market-implied returns

        # BL posterior
        posterior_sigma = inv(inv(self.tau * sigma) + P.T @ inv(omega) @ P)
        posterior_mean = posterior_sigma @ (inv(self.tau * sigma) @ pi + P.T @ inv(omega) @ Q)

        # Optimal weights (mean-variance)
        weights = inv(sigma) @ posterior_mean
        return weights / weights.sum()  # normalize to sum to 1
```

## Effort: Medium
- Requires cross-domain return estimation and correlation
- New file: `src/sibyl/trading/portfolio_allocator.py`
- Wire into `src/sibyl/execution/live_trader.py` capital distribution
- Add `PortfolioConfig` to `src/sibyl/config/schema.py`

## Expected Impact
- Automatically up-weights crypto (higher AUC) and down-weights NFL/economics
- Removes manual `capital_per_domain` config knob
- Handles seasonal domains (NFL, MLB) gracefully via near-zero correlation assumption

## Sibyl-Specific Considerations
- Cross-domain covariance needs 30+ days of parallel trading data across domains; before that, use diagonal (assume independence)
- View confidence can be derived from model AUC or Brier score
- NFL and MLB are seasonal (no overlap with each other), so covariance estimation is tricky — may need to assume zero cross-sport correlation
- Crypto is 24/7, economics is event-driven; these have the most available data for covariance estimation
