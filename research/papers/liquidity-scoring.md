# Pre-Trade Liquidity Gate

## Summary

Score market liquidity from spread, depth, and volume into a single [0,1] metric; reject trades that fall below a minimum threshold.
Thin order books near contract expiry can result in positions that cannot be exited at reasonable prices, converting paper profits into realized losses.
A lightweight liquidity gate in the risk manager prevents entering positions where exit cost exceeds the edge being captured.

## Key Paper

- CME Group, "Reassessing Liquidity" (2025)
- "General Theory of Liquidity Provisioning for Prediction Markets" (2024) — https://arxiv.org/html/2311.08725v2
- The prediction market paper models AMM and CLOB liquidity jointly; the CME piece covers institutional spread/depth analysis

## Why It Works for Sibyl

Kalshi prediction markets can have very thin order books near expiry — sometimes only 1-3 resting orders at any price level.
Without a liquidity check, the system can enter positions at a wide market price and then be unable to exit without crossing a spread that erases the entire edge.
The gate is asymmetric: it only blocks entry when liquidity is insufficient, never forcing an exit into an illiquid market.

## Implementation Sketch

```python
# risk/risk_manager.py — new liquidity layer
import math

def _compute_liquidity_score(
    self, spread: int, depth: int, volume_24h: int
) -> float:
    """Returns liquidity score in [0, 1]. Higher is more liquid."""
    if spread <= 0:
        return 0.0
    spread_score = 1.0 / spread                        # tighter spread = better
    depth_score = math.log1p(depth) / math.log1p(1000) # log-normalized depth
    volume_score = math.log1p(volume_24h) / math.log1p(10000)
    w1, w2, w3 = 0.4, 0.35, 0.25
    raw = w1 * spread_score + w2 * depth_score + w3 * volume_score
    return min(1.0, raw)

def check_liquidity(self, market_data: MarketData) -> bool:
    score = self._compute_liquidity_score(
        market_data.spread, market_data.depth, market_data.volume_24h
    )
    return score >= self.config.min_liquidity_score  # e.g. 0.2
```

## Effort: Low

- Score computation is ~15 LOC in `risk_manager.py`
- `MarketData` dataclass needs `spread`, `depth`, `volume_24h` fields (may already exist partially)
- `live_trader.py` passes live order book data to `MarketData` on each poll cycle

## Expected Impact

- Prevents entering positions with effective spread > 5 cents where exit cost destroys edge
- Particularly valuable near contract expiry (last 24h) when books thin dramatically
- Zero false positives in paper trading (paper client has unlimited liquidity) — only activates live

## Sibyl-Specific Considerations

- Risk manager has layered architecture (L1: kill switch, L2: position limits, L3: feature health) — liquidity fits as L2.5 between position limits and feature health checks
- Paper client (`markets/paper_client.py`) should bypass liquidity gate or always return score=1.0 to avoid blocking paper trades
- All 5 domains trade on Kalshi CLOB — one implementation covers everything; no per-domain customization needed
- Config addition: `[risk] min_liquidity_score = 0.2` with sensible default; expose in `TraderConfig`
- Log liquidity score alongside signal metadata in the JSONL trade log for post-hoc analysis of skipped trades
