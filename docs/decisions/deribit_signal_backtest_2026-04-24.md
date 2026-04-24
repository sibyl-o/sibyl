# Deribit Signal Backtest (2026-04-24)

Research-only end-to-end validation (ADR-002). Simulates the `edge_scanner_service.py` -> OCaml `vol_arb` pipeline via a Python surrogate for the OCaml strategy.

## Simplification note

The OCaml `ocaml/lib/trading/vol_arb.ml` strategy is not directly callable from Python. This backtest substitutes a Python surrogate:

```
signal = sign(RV - IV)
size   = tanh(|RV - IV| / median_gap)
pnl    = signal * size * next_period_return  (perp proxy)
```

## Per-asset PnL

| Asset | N | Total bps | Avg bps | Win% | Kalshi Win% | Kalshi bps |
|-------|---|-----------|---------|------|-------------|------------|
| BTC-PERPETUAL | 32 | 1095.1 | 34.22 | 53.1 | 53.1 | 1000.0 |
| ETH-PERPETUAL | 32 | 1432.3 | 44.76 | 46.9 | 46.9 | -1000.0 |

## Totals

- Deribit PnL: **2527.4 bps** across 64 obs, win rate **50.0%**
- Kalshi proxy PnL: **0.0 bps**, win rate **50.0%**

## Verdict

**Should Deribit be a live venue in Q3?** `PROMOTE_TO_LIVE_Q3`

Deribit outperforms the Kalshi directional proxy on the same signal set. Recommend promoting to paper-live pilot in Q3.

Full per-row output: `data/validation/deribit_backtest.parquet`.
