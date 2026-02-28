# Favorite-Longshot Bias Exploitation on Kalshi

## Summary
Documented, persistent structural inefficiency on Kalshi: contracts priced below 10¢ lose more than 60% of invested capital, while contracts above 50¢ earn statistically significant positive returns. Additionally, Polymarket leads Kalshi in price discovery, creating economically meaningful cross-venue arbitrage windows.

## Key Papers
- **Burgi et al. 2025** — "The Economics of the Kalshi Prediction Market" — UCD WP2025_19
  - Kalshi contracts <10¢: negative expected return >60% of money lost
  - Contracts >50¢: statistically significant positive expected returns
  - Bias is structural (behavioral overweighting of low-probability events) and persistent
  - Fed Reserve study confirms: https://www.federalreserve.gov/econres/feds/files/2026010pap.pdf

- **Ng et al. 2025** — "Price Discovery and Trading in Modern Prediction Markets" — SSRN 5331995
  - Polymarket leads Kalshi in price discovery (higher information share)
  - Cross-venue price discovery lag creates documented arbitrage windows
  - Arbitrage is economically meaningful (exceeds transaction costs)

## Why It Works for Sibyl
This is the lowest-effort, highest-certainty alpha source in the entire registry:

1. **No model change needed**: Adjust `min_edge` by contract price bucket in DirectionalStrategy
2. **Documented by Fed Reserve**: This isn't a backtest artifact — it's confirmed by regulators
3. **Behavioral origin**: The bias comes from probability weighting (Kahneman-Tversky), which doesn't get arbitraged away because individual contracts are too small for institutional capital
4. **Cross-venue**: Sibyl already has `CrossExchangeArbStrategy` and `SmartOrderRouter`

## Implementation
```python
# In DirectionalStrategy._check_edge():
PRICE_BUCKET_MIN_EDGE = {
    (0, 10): 0.15,   # Longshots: require 15% edge (they're almost always overpriced)
    (10, 25): 0.08,  # Low-prob: require 8% edge
    (25, 50): 0.05,  # Mid-range: standard 5% edge
    (50, 75): 0.03,  # Favorites: allow 3% edge (they're underpriced)
    (75, 100): 0.04, # Strong favorites: 4% edge (slight reversion at extremes)
}
```

## Effort: Low
- Modify: `src/sibyl/trading/directional.py` — price-bucket `min_edge` lookup (~20 lines)
- Optional: add cross-venue price discovery lag signal from `PriceDiscoveryShare`

## Expected Impact
- Immediate Sharpe improvement by avoiding persistent negative-EV longshot trades
- Risk reduction: longshot contracts have the worst risk/reward in the Kalshi ecosystem
- Cross-venue arb window exploitation using existing infrastructure
