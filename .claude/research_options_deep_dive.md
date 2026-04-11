# Options Deep Dive — Complete Research (2026-04-11)

## 5-Agent Analysis Summary

### Agent Results
1. **OCaml Explorer**: 5 pricing models (BS/SVI/SABR/Heston/Rough Heston), 7 strategies, 9-layer risk, 1131 tests. Missing: higher-order Greeks (vanna/charm/volga), roll management, American options (LSM).
2. **Python Explorer**: PublicClient complete (multi-leg, preflight), VRP strategy generates signals but no executor connects them to orders. KellyOptionsCalculator ready. 30 UW options features wired.
3. **SOTA Researcher**: Israelov & Nielsen (2014/2015) — covered calls cap upside on value portfolios. PUT Index (CSPs) outperforms BXM (CCs) by ~1%/yr. VRP positive 87% of the time (Bollerslev 2009). Iron condors: 15-delta, 45 DTE, 70% win rate → 86% with management.
4. **Code Architect**: Full blueprint — OptionsStrategy ABC, per-strategy modules, GreeksRiskGate (layer 7), UW aggregator, roll manager, conviction→strategy routing matrix.
5. **Code Reviewer**: 3 CRITICAL bugs (Alpaca order_class, deep hedger unbounded signals), 5 IMPORTANT (all fixed).

## Key Strategy Parameters (from SOTA research)

### Covered Calls (selective, not blanket)
- Only on LOW conviction positions (IC < 0.05)
- Delta: 0.10 (far OTM — counterintuitive but backtests best)
- DTE: 30 days
- IV percentile: > 66th (only sell expensive vol)
- Never through earnings
- Exit: hold to expiration

### Cash-Secured Puts (wheel entry)
- Only on HIGH conviction not-held (IC > 0.10, model_prob > 0.60)
- Delta: 0.20-0.30 (10-15% OTM)
- DTE: 30-45 days
- IV Rank: > 50
- Max 5% portfolio per underlying
- Exit: assignment (switch to CC) or 50% profit

### VRP Harvest
- Entry: IV-RV spread ≥ 4 vol pts
- VIX tiers: full @ <20, 80% @ <30, 50% @ <40, 25% @ <50, 0% @ >50
- Strategy: 30-delta strangle (not ATM straddle)
- Tail hedge: buy 5-10 delta puts (costs 15-20% of premium)
- Max 2% portfolio per position

### Iron Condors
- Short delta: 15-20 (70% base win rate)
- DTE: 45 days
- IV Rank: > 50
- Width: $5-10
- Management: 50% profit take, 21 DTE exit
- Max 2-3% portfolio per IC, max 5 concurrent

### Protective Puts
- Only on concentrated positions (>8-10% of portfolio)
- Delta: 0.05-0.10 (far OTM floor)
- DTE: 60-90 days
- Buy when IV Rank < 30 (cheap vol)
- Fund with CC premium (collar)

## Strategy Routing Matrix
| Conviction | IV Rank | GEX | Strategy |
|---|---|---|---|
| Low (IC<0.05), has position | >30 | any | Covered Call |
| High (IC>0.10), no position | >40 | +1 | Cash-Secured Put |
| Neutral | >50 | +1 | Iron Condor |
| Any, concentrated position | any | -1 | Protective Put |
| Any, SPY/QQQ | >50 | +1 | VRP Strangle |

## Risk Limits ($25k portfolio)
| Metric | Limit |
|---|---|
| Max single-position loss | 2% ($500) |
| Max portfolio at risk from options | 20% ($5,000) |
| Max concurrent short positions | 8 |
| Max same-sector shorts | 3 |
| VIX circuit breaker | Close all shorts if VIX > 40 |
| Net delta cap | ±0.30 notional |
| Theta target | +$2.50-5.00/day |
