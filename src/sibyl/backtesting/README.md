# Backtesting

Portfolio-level multi-domain backtesting, walk-forward analysis, and realistic fill simulation. Includes a live-pipeline replay that runs historical data through the exact production strategy/risk/executor/PnL stack, plus strategy-specific simulators (put-write, Festina composite IC) and a parameter-sweep harness.

## Components

| Module | Purpose |
|--------|---------|
| `walk_forward_live.py` | `WalkForwardLiveBacktester` — replays historical parquet through the SAME `DirectionalStrategy`/`RiskManager`/`TradeExecutor`/`PnLTracker` as live, with `PaperMarketClient` as the simulated exchange. Optional futures pipeline (gated). |
| `walk_forward.py` | `WalkForwardBacktester` — anchored/rolling out-of-sample protocol with embargo periods to prevent lookahead bias. |
| `multi_domain.py` | `MultiDomainBacktester` — runs per-domain backtests, merges bet streams for portfolio metrics (combined Sharpe, max DD, attribution, diversification); integrates `RebalancingEngine`. |
| `festina_ic_backtest.py` | Composite-level cross-sectional Spearman Rank IC of the Festina conviction composite vs T+horizon excess return over SPY (`composite_rank_ic`, `aggregate`). |
| `put_write_backtest.py` | `simulate()` — historical sim of the Track B SPY/SPX put-write strategy under the live orchestrator's gates; includes Black-Scholes put pricing and yfinance data loading. |
| `winprob.py` | Shared win-probability result types (`WinProbReport`, `winprob_metrics`) for the NHL/MLB/NFL autopilot backtesters — hit-rate/Brier only (no odds/CLV/Kelly). |
| `lob_replay.py` | `LOBReplayEngine` — order-book walk for realistic fills (VWAP slippage, partial fills, participation limits), replacing the flat-cost assumption. |
| `pmxt_loader.py` | `PMXTDataLoader` — loads Polymarket LOB snapshots/trades from `data/pmxt/{condition_id}/` parquet for replay. |
| `futures_drivers.py` | Pure-logic per-day drivers (`BacktestMtmDriver`, `BacktestMarginEnforcer`, `BacktestRollDriver`) gluing futures production modules to historical fixtures; gated by `enable_futures_pipeline` (default off). |
| `sweep_runner.py` | Parameter-sweep harness — fans a grid of `SweepConfig` cells to a `ProcessPoolExecutor`, runs the matching backtester per cell, writes per-cell JSON + aggregate summary. |

## Notes

- `walk_forward_live._load_data` fails loudly for PG-backed domains (nfl/mlb/nhl/economics) rather than silently globbing empty parquet.
- The futures pipeline in `walk_forward_live` is import-gated: with `enable_futures_pipeline=False` no futures modules are instantiated.
- `sweep_runner` always uses processes (never threads) because backtesters hold pandas state + open DB connections.
