# Thompson Sampling for Strategy Selection

## Summary

Maintain a Beta(α, β) posterior over each strategy's win rate; at each trade cycle, sample from each posterior and select the strategy with the highest sample.
Update α on profitable trades, β on losing trades — the posterior naturally concentrates on better-performing strategies while continuing to explore underutilized ones.
This provides principled explore/exploit without the brittle epsilon-greedy threshold tuning that ad-hoc strategy rotation requires.

## Key Paper

- "Strategy Selection Using MAB in Financial Markets" (2024) — https://link.springer.com/article/10.1007/s10614-025-11090-0
- Benchmarks Thompson sampling against UCB1 and epsilon-greedy for strategy switching; Thompson dominates on risk-adjusted returns

## Why It Works for Sibyl

Sibyl has 5 strategies (directional, market maker, hybrid, arbitrage, stat arb) but currently only uses one per run.
Different market regimes favor different strategies — directional when edge is strong, market maker when markets are choppy and spreads are wide.
Thompson sampling lets the system discover which strategy is working now without a manual regime-detection step, using only realized P&L as signal.

## Implementation Sketch

```python
# trading/strategy_selector.py (new file, ~50 LOC)
import random
import json

class ThompsonStrategySelector:
    def __init__(self, strategies: list[str]):
        self.alpha = {s: 1.0 for s in strategies}  # successes + 1 (uniform prior)
        self.beta  = {s: 1.0 for s in strategies}  # failures  + 1

    def select(self) -> str:
        samples = {
            s: random.betavariate(self.alpha[s], self.beta[s])
            for s in self.alpha
        }
        return max(samples, key=samples.get)

    def update(self, strategy: str, reward: float) -> None:
        if reward > 0:
            self.alpha[strategy] += 1.0
        else:
            self.beta[strategy] += 1.0

    def to_dict(self) -> dict:
        return {"alpha": self.alpha, "beta": self.beta}

    @classmethod
    def from_dict(cls, data: dict, strategies: list[str]) -> "ThompsonStrategySelector":
        sel = cls(strategies)
        sel.alpha.update(data.get("alpha", {}))
        sel.beta.update(data.get("beta", {}))
        return sel
```

## Effort: Low

- ~50 LOC new file (`trading/strategy_selector.py`), no new dependencies
- Integration point: `live_trader.py._poll_cycle()` calls `selector.select()` before generating signals
- Persistence: serialize Beta params to JSON alongside model files for continuity across restarts

## Expected Impact

- Eliminates the need to manually pick a strategy in the trader config — selector adapts over time
- In regimes where directional has edge, it gets selected ~80%+ of the time within 50 trades
- Occasional exploration of non-dominant strategies provides a natural circuit breaker if regime shifts

## Sibyl-Specific Considerations

- Precursor to full contextual bandits (P4 item in research registry) — Thompson is simpler (no feature context) but captures the key explore/exploit dynamic
- Reward signal options: binary (P&L > 0 → win) or continuous (normalize P&L to [0,1] → fractional update); start with binary for simplicity
- Beta params serialize to JSON naturally — store at `models/strategy_selector.json` alongside `registry.json`
- Strategy objects already implement a common `TradingStrategy` ABC — `selector.select()` returns a strategy name, look up instance in `factory.py` strategy map
- For paper trading validation: run both selector-driven and fixed-strategy modes in parallel and compare P&L over 200+ trades
