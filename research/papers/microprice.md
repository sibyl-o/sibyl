# Stoikov Microprice Estimator

## Summary
Mid price is a biased estimator when the order book is imbalanced. Microprice adjusts: `microprice = mid + imbalance * half_spread * G` where G is a learned adjustment factor. Approximately 20 LOC.

## Key Paper
- Stoikov (2018), "The Micro-Price: A High Frequency Estimator of Future Prices" — SSRN

## Why It Works for Sibyl
Edge calculation = model_prob - market_price. If market_price is biased (using naive mid), edge estimate is biased. Microprice removes this systematic error. The `round() not int()` fix from earlier sessions addressed a similar pricing bias.

## Implementation Sketch
```python
def compute_microprice(bid: int, ask: int, bid_size: int, ask_size: int) -> float:
    """Stoikov microprice from order book top-of-book.

    All prices in cents (Kalshi convention).
    """
    mid = (bid + ask) / 2
    imbalance = bid_size / (bid_size + ask_size)  # 0 to 1
    half_spread = (ask - bid) / 2
    # G ~= 1 for small spreads, calibrate from historical data
    return mid + (imbalance - 0.5) * half_spread * 2
```

## Effort: Low
- ~20 LOC, no new dependencies
- New file: `src/sibyl/execution/microprice.py`
- Update `src/sibyl/trading/directional.py` `_get_market_price()` to use microprice

## Expected Impact
- Removes systematic bias in edge estimates caused by order book imbalance
- Most impactful for wide-spread contracts (5-10 cent spread common on Kalshi)
- Prevents entering positions where apparent edge is actually order book artifact

## Sibyl-Specific Considerations
- Kalshi reports bid/ask sizes in their market data API response
- For tight spreads (1-2 cents), microprice ≈ mid — minimal impact
- The adjustment factor G should ideally be calibrated per market/domain, but G=1 (linear) is a good default
- Consider logging microprice vs mid delta to measure impact before fully switching over
