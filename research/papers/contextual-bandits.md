# Contextual Bandits for Strategy Selection

## Summary

Use LinUCB or Thompson Sampling to select which trading strategy to use per contract
based on current market state. Currently, strategy selection is manual (via config).

## Key Paper

- Li, L. et al. (2010), "A Contextual-Bandit Approach to Personalized News Article Recommendation"
- Adapted: strategy = article, market state = user context, trade P&L = reward

## Why Bandits for Strategy Selection

Sibyl has 5 strategies, each optimal in different contexts:

| Strategy | Best When |
|----------|-----------|
| Directional | Clear ML edge, sufficient liquidity |
| MarketMaker | Two-sided book, uncertain direction |
| Hybrid | Moderate edge, wants both spread + direction |
| Arbitrage | YES+NO parity exists (rare, fleeting) |
| StatArb | Mean-reverting pairs, z-score extremes |

Manual selection (via TOML config) is static. A bandit learns:
- "In high-vol regimes, MarketMaker outperforms Directional"
- "Near expiry, Directional is better because spreads widen"
- "When model confidence > 0.8, Directional sizing dominates"

## LinUCB Approach

```python
# Context features for strategy selection
context = [
    vol_regime,           # 0/1/2
    model_confidence,     # 0-1
    tte_hours,            # time to expiry
    bid_ask_spread,       # market liquidity
    recent_strategy_pnl,  # rolling P&L per strategy
    hour_of_day,          # time-of-day effects
]

# LinUCB selects strategy with highest UCB:
# UCB_a = x^T @ theta_a + alpha * sqrt(x^T @ A_a^{-1} @ x)
```

## Delayed Reward Problem

Major challenge: trade outcome isn't known until settlement (hours to days later).

Solutions:
1. **Mark-to-market reward**: Use unrealized P&L at next poll cycle as proxy reward
2. **Batched updates**: Accumulate settlements, update bandit weekly
3. **Hybrid**: Use immediate (spread capture) + delayed (directional) reward signals

## Implementation Sketch

```python
# trading/strategy_selector.py
class StrategySelector:
    def __init__(self, strategies: list[TradingStrategy], alpha: float = 0.5):
        self._strategies = strategies
        self._bandits = {s.name: LinUCBArm(n_features) for s in strategies}

    def select(self, context: np.ndarray) -> TradingStrategy:
        ucbs = {name: arm.ucb(context) for name, arm in self._bandits.items()}
        best = max(ucbs, key=ucbs.get)
        return next(s for s in self._strategies if s.name == best)

    def update(self, strategy_name: str, context: np.ndarray, reward: float):
        self._bandits[strategy_name].update(context, reward)
```

## Effort: Medium

- No external deps (LinUCB is ~50 lines of numpy)
- Operational complexity: delayed rewards, exploration-exploitation balance
- Need to accumulate enough trades per strategy for reliable updates (~100+)
- Cold start: equal exploration across strategies initially

## Expected Impact

- Strategy selection is high-leverage: wrong strategy → zero P&L or losses
- Expected: 10-20% improvement in risk-adjusted returns
- Most impact during regime transitions where optimal strategy changes

## Sibyl-Specific Considerations

- `LiveTrader._poll_cycle()` currently uses a single strategy (from config)
- Need to support per-contract strategy selection in the trading loop
- 5 strategies = 5 arms → manageable exploration space
- Reward signal: `PnLTracker` provides per-contract P&L at settlement
- Could start with 2 strategies (Directional + MarketMaker) to reduce exploration cost
- Alpha (exploration bonus) should decay over time as bandit learns
- Persistence: save bandit state (theta matrices) to JSON alongside signal registry
