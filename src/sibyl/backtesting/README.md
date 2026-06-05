# Backtesting

Out-of-sample evaluation harnesses for the trading stack: pure-array walk-forward IC/Brier scoring, a production-pipeline replay that runs historical data through the *same* `RiskManager`/`TradeExecutor`/`PnLTracker`, portfolio-level multi-domain merging, Festina composite-IC validation, a strategy-specific put-write simulation, LOB-replay fill modeling, and a process-isolated parameter sweep driver. Monetary values stay in **cents**.

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `walk_forward_live.py` | `WalkForwardLiveBacktester` + `LiveBacktestConfig`/`LiveBacktestResult`: replays historical parquet through the production pipeline (`PaperMarketClient` as the simulated exchange, one `poll_cycle()` per step, real settlements). Opt-in futures pipeline (MtM/margin/roll drivers). `_load_data` **fails loudly** for PG-backed domains. |
| `walk_forward.py` | `WalkForwardBacktester` + `WalkForwardConfig`: pure-array anchored/rolling walk-forward over pre-computed predictions+labels, with embargo. Emits per-fold + aggregated OOS accuracy/Brier/Sharpe/max-DD + `degradation_ratio`. |
| `multi_domain.py` | `MultiDomainBacktester`: runs per-domain backtests independently, merges weighted P&L streams into portfolio Sharpe, max-DD, cross-domain correlation matrix, and diversification ratio. Pre-computed or Kelly-simulation modes. |
| `festina_ic_backtest.py` | `composite_rank_ic()` / `aggregate()`: per-Festina-run cross-sectional Spearman Rank IC of the conviction *composite* (not per-source) vs T+H excess return vs SPY. Reuses Festina `excess_forward_return` + `rank_correlation`; no scipy. |
| `winprob.py` | Shared win-probability result types (`WinProbReport`/`WinProbSeasonReport`/`WinProbPrediction`) + `winprob_metrics()` for the NFL/NHL/MLB autopilot backtesters. Maps a report → autopilot canary `{hit_rate, ic}` (IC = Brier skill score). |
| `put_write_backtest.py` | `simulate()` + `BacktestResult`: historical sim of the Track B SPY/SPX put-write strategy (10-delta puts, third-Friday expiry, hold-to-expiry), mirroring the live orchestrator + OCaml planner gates. Answers "would this have made money?" before funding. |
| `futures_drivers.py` | `BacktestMtmDriver` / `BacktestMarginEnforcer` (+ `MarginCallEvent`) / `BacktestRollDriver`: thin per-day glue between production futures modules (MtM settler, MarginManager, RollScheduler) and a historical-settle fixture. Gated by `LiveBacktestConfig.enable_futures_pipeline`. |
| `lob_replay.py` | `LOBReplayEngine` + `LOBReplayConfig`/`LOBFillResult`: walks the order book for VWAP slippage, partial fills, and participation-rate-limited fills — replaces the flat-cost fill assumption. |
| `pmxt_loader.py` | `PMXTDataLoader` + `PMXTConfig`/`PMXTMarketData`: loads Polymarket LOB snapshots/trades from `data/pmxt/{condition_id}/*.parquet` for replay-based fill simulation. |
| `sweep_runner.py` | `run_sweep()` / `enumerate_grid()` / `run_single()` + `SweepConfig`/`SweepResult`: fans a parameter grid to a `ProcessPoolExecutor` (one process per cell), dispatches to each backtester's public API, writes atomic per-cell JSON + `summary.jsonl`/`summary.md` sorted by Sharpe. |

## Architecture / Data Flow

Two distinct evaluation paths, plus shared result types and a sweep driver over both:

```
  Pure-array path (fast, model-agnostic)
    predictions[], labels[], (pnl[]) ──▶ WalkForwardBacktester ──▶ WalkForwardResult (OOS folds)
    predictions_by_domain ────────────▶ MultiDomainBacktester ──▶ MultiDomainResult (portfolio)
    festina_runs + price store ───────▶ composite_rank_ic ─▶ aggregate ─▶ CompositeICSummary

  Production-replay path (high fidelity)
    historical parquet
        │  _load_data(domain, …)          ← raises for nfl/mlb/nhl/economics w/o data_dir
        ▼
    PaperMarketClient.set_price() ──▶ poll_cycle()
        └─▶ DirectionalStrategy → RiskManager → TradeExecutor → PnLTracker → SettlementBus
        (opt-in) ──▶ BacktestMtmDriver / BacktestMarginEnforcer / BacktestRollDriver
        ▼
    LiveBacktestResult

  Sweep driver
    SweepConfig grid ──▶ ProcessPoolExecutor(one process/cell) ──▶ {multi_domain,walk_forward,festina,put_write}
                                                                  ──▶ per-cell JSON + summary.{jsonl,md}
```

`winprob.py` is the cross-domain glue for the autopilot: the NFL/NHL/MLB walk-forward backtesters emit `WinProbReport`, and `winprob_metrics()` is duck-typed on `season_reports[].predictions[].{predicted_win_prob, home_won}` so the same mapper also accepts the NFL `BacktestReport`.

## Thresholds / Knobs / Gotchas

- **PG-backed-domain fail-loud** (`walk_forward_live.py`): `_load_data` raises `ValueError` for `_PG_BACKED_DOMAINS = {nfl, mlb, nhl, economics}` when no explicit `data_dir` is passed — those domains live in PostgreSQL, not `data/{domain}/*.parquet`, so the generic glob would silently return `[]` and produce a *zeroed* `LiveBacktestResult`. Use the named PG-aware backtester (`NFLBacktester`/`MLBBacktester`/`NHLBacktester`/`EconomicsBacktester`) or `sibyl backtest {domain}`. To force the parquet path, pass a `data_dir` of pre-materialized snapshots.
- **Futures pipeline is opt-in**: `LiveBacktestConfig.enable_futures_pipeline` defaults `False`; when `False` the backtester never imports/instantiates the `futures_drivers`. `futures_abort_on_margin_call` defaults `True`. Margin breach fires when `MarginSnapshot.margin_utilization_pct` exceeds `MarginManager.config.kill_switch_utilization_pct` (default `0.85`).
- **`LiveBacktestConfig` defaults**: `initial_capital_cents = 10_000` ($100), `domain = "crypto"`, `model_dir = "models/crypto_v16b"`, `min_edge_cents = 3`, `kelly_fraction_cap = 0.25`, `max_position_pct = 0.5`, `max_exposure_pct = 0.8`, `max_daily_loss_pct = 0.10`, `max_drawdown_pct = 0.30`, `CostModel(slippage_cents=1)`.
- **`WalkForwardConfig` defaults**: `train_bars = 252`, `test_bars = 63`, `embargo_bars = 5`, `anchored = True` (expanding window), `min_train_bars = 126`; `step_bars = None` → step equals `test_bars`. Edge floor `< 0.02` produces zero P&L; Sharpe annualized at `sqrt(252)`.
- **Multi-domain modes**: pass `predictions_by_domain` **and** `labels_by_domain` or `run()` returns an empty `MultiDomainResult()`. All-zero weights → equal-weight. `diversification_ratio` is floored at `1.0` (negative raw values from sign mismatches clamp up). Kelly sim assumes a flat 50¢ market baseline.
- **Festina composite IC** (`festina_ic_backtest.py`): `horizon_days = 90` (production default), `benchmark = "SPY"`, `max_slippage_days = 5`. `rank_ic` is `None` when a cohort has `< 2` tickers with valid forward returns. `ic_ir` is **unsigned** here (a persistently-wrong composite yields a *negative* IR) — do **not** apply autofit's clip-at-zero rule. `hit_rate` denominator counts only non-zero composite calls.
- **LOB replay** (`lob_replay.py`): `max_participation_rate` default `0.10`, validated to `(0, 1]` in `__post_init__` (raises otherwise); `enable_partial_fills = True`, `impact_model ∈ {"linear","sqrt"}`.
- **Sweep harness** (`sweep_runner.py`): only `_VALID_BACKTESTERS = {multi_domain, walk_forward, festina, put_write}` dispatch. Hard process isolation (a crash/OOM in one cell never poisons the rest), atomic `.tmp`-rename writes, per-cell timeout default `3600s`. `run_sweep` never raises — failures surface as `SweepResult.status == "failed"`.
- **Put-write caveats** (`put_write_backtest.py`): entry Mondays only, `vix_max` default `30`, `max_drawdown_pct` `12%`; the un-hedged baseline (1×2 tail-hedge spread NOT simulated), $0.65/contract commission round-trip, 1.5% mid slippage on entry.

## See also

- CLAUDE.md **Module Map** → `src/sibyl/backtesting/` row (`MultiDomain + WalkForwardLive + FestinaIC backtesters`, `winprob.py`).
- `docs/KEY_CLASSES.md` for the full class catalog with descriptions.
