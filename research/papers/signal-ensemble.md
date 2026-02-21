# Multi-Strategy Signal Voting

## Summary
Sibyl has 5 strategies but currently routes each contract to one. When multiple strategies independently signal the same direction on the same contract, that agreement is higher-conviction than any single signal. This technique collects signals from all strategies for each contract and combines them via confidence-weighted voting before passing to the risk manager.

## Key Paper
- "Revisiting Ensemble Methods for Stock and Crypto Trading" (FinRL, 2025) — https://arxiv.org/html/2501.10709v1

## Why It Works for Sibyl
When directional AND stat-arb both say "buy KXBTC-26-UP at 60", the probability of both being wrong is lower than either alone. Confidence-weighted aggregation rewards strategies that are more certain while still incorporating weaker signals. Unanimous agreement across strategies can justify a higher Kelly fraction, improving expected value per trade.

## Implementation Sketch
```python
class SignalCombiner:
    def combine(self, signals: list[Signal]) -> Signal | None:
        if not signals:
            return None
        # Confidence-weighted average
        total_weight = sum(abs(s.confidence) for s in signals)
        if total_weight == 0:
            return None
        weighted_edge = sum(s.edge * abs(s.confidence) for s in signals) / total_weight
        agreement = len(set(s.direction for s in signals)) == 1
        return Signal(edge=weighted_edge, confidence=total_weight, unanimous=agreement)
```

## Effort: Low
- ~40 LOC, no new dependencies
- New file: `src/sibyl/trading/signal_combiner.py`
- Modify `src/sibyl/execution/live_trader.py` to collect signals from multiple strategies per contract before calling risk manager

## Expected Impact
- Higher-conviction trades when strategies agree — fewer but more accurate entries
- Unanimous agreement flag can boost Kelly fraction (e.g., multiply by 1.2 when all agree)
- Disagreement between strategies acts as a natural veto — reduces false positives
- Complements EVT-CVaR (evt-cvar.md) by reducing trade frequency at the cost of fewer misses

## Sibyl-Specific Considerations
- Only useful once multiple strategies are active on the same contracts; currently directional is the only active strategy
- Becomes valuable after thompson-strategy activates multi-strategy routing
- Code targets: new `signal_combiner.py` + `live_trader.py` signal collection loop
- Direction must be normalised before voting (buy/sell, not raw edge sign) to avoid double-counting
- Cap total_weight to prevent a single high-confidence strategy from dominating when others abstain
