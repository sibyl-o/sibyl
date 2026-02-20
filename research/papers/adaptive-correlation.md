# Adaptive Correlation (EWMA Cross-Asset)

## Summary

Replace hardcoded `cross_group_correlation = 0.7` with rolling EWMA correlation
computed from actual cross-asset returns each cycle.

## Key Paper

- Engle, R. (2002), "Dynamic Conditional Correlation: A Simple Class of Multivariate GARCH Models"

## Why It Matters

BTC/ETH correlation ranges 0.4–0.95 depending on regime:
- Bull markets: ~0.85-0.95 (everything goes up together)
- Bear/crash: ~0.90-0.98 (flight to quality, high correlation)
- Sideways/divergence: ~0.40-0.60 (ETH defi narrative vs BTC store-of-value)

Hardcoded 0.7 **underestimates** risk in crash regimes (should be 0.95) and
**overestimates** risk in divergence regimes (should be 0.45).

## Implementation Sketch

```python
# directional.py :: on_cycle_start()
def _update_correlation(self):
    """Compute EWMA correlation from recent cross-asset returns."""
    if len(self._return_history) < 20:
        return  # Keep default until enough data

    btc_returns = self._return_history["BTC"][-60:]
    eth_returns = self._return_history["ETH"][-60:]

    # EWMA with span=20 (halflife ~14 days for daily data)
    weights = np.array([(1 - 2/(20+1))**i for i in range(len(btc_returns)-1, -1, -1)])
    weights /= weights.sum()

    cov = np.average(
        (btc_returns - np.average(btc_returns, weights=weights))
        * (eth_returns - np.average(eth_returns, weights=weights)),
        weights=weights
    )
    std_b = np.sqrt(np.average((btc_returns - np.average(btc_returns, weights=weights))**2, weights=weights))
    std_e = np.sqrt(np.average((eth_returns - np.average(eth_returns, weights=weights))**2, weights=weights))

    corr = cov / (std_b * std_e) if std_b > 0 and std_e > 0 else 0.7
    self._live_correlation = np.clip(corr, 0.0, 1.0)
```

## Effort: Low

- ~10 lines of code in `on_cycle_start()`
- Need cross-asset price history from `CryptoPriceService` (already available)
- No new dependencies (numpy already imported)

## Expected Impact

- Prevents correlated position blowups in crash regimes
- Allows larger total exposure in divergence regimes (higher capital efficiency)
- Net: 5-15% improvement in risk-adjusted returns

## Sibyl-Specific Considerations

- `_get_correlation_group()` already groups by asset — BTC contracts in one group, ETH in another
- `group_kelly_cap` and `portfolio_kelly_cap` use `cross_group_correlation` for portfolio-level sizing
- Only crypto domain has cross-asset correlation; NFL teams are assumed independent (correct)
- Fallback to 0.7 when insufficient data (cold start)
