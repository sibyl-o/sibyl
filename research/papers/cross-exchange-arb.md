# Cross-Exchange Arbitrage (Kalshi ↔ Polymarket)

## Status: Implementing (C6 strategy + C7 orchestration)

## Core Idea

Binary contract arbitrage: if BTC >$100K YES is 40¢ on Kalshi and 55¢ on
Polymarket, buy YES on Kalshi + NO on Polymarket. Total outlay = 40 + 45 = 85¢,
guaranteed payout = 100¢, profit = 15¢/contract (minus fees).

## Implementation

### Phase 1 (C6) — Strategy Layer
- `CrossExchangeArbStrategy.scan_opportunities()` evaluates matched contracts
- Emits paired signals with `target_exchange` metadata
- `on_fill()` tracks both legs, computes profit when both fill
- `get_stale_pairs()` identifies unhedged positions exceeding timeout

### Phase 2 (C7) — Orchestration Layer
- `DualExchangeExecutor` routes signals to correct exchange executor
- `ArbOrchestrator` runs scan→execute→monitor loop as separate async task
- Factory `create_arb_trader()` creates (LiveTrader, ArbOrchestrator) tuple
- CLI: `sibyl arb` command with configurable scan interval

## Key Design Decisions

1. **Composition over modification**: LiveTrader untouched for single-exchange
2. **Parallel scanning**: asyncio.gather for Kalshi + Polymarket scanners
3. **Resilient**: one scanner failure doesn't crash the other
4. **Risk-gated**: all arb signals pass through RiskManager before submission

## References

- Becker (2025): maker positioning structural alpha (+2.24pp)
- Binary contract arbitrage fundamentals: price_A + (100 - price_B) < 100
