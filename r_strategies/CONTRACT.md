# R strategy contract

R-authored continuous-PnL strategies that feed the `StrategyTournament` (PSR/DSR
scoring → autonomous paper→shadow promotion). The Python harness
`sibyl.research.r_strategy_runner` invokes each one and scores its output.

This is **paper / research only** — it produces a return series for the flywheel
to learn from. Nothing here routes capital.

## Invocation

```
Rscript <strategy>.R --as-of YYYY-MM-DD --data-dir <prices_dir> --out <returns.jsonl>
```

- `--as-of` — point-in-time cutoff. The backtest must use **no data after this
  date** (the helpers' `rstrat_load_prices` enforces `date <= as_of`).
- `--data-dir` — directory of `<TICKER>.parquet` files with columns
  `date, open, high, low, close, volume, vwap` (the `EquityDataStore` layout).
- `--out` — path to write the result.

## Output

JSONL — one line per day, ascending:

```
{"date": "2024-01-03", "return": 0.0012}
{"date": "2024-01-04", "return": -0.0007}
```

`return` is the strategy's **daily fractional** portfolio return (net is fine;
gross is acceptable for a first cut). This is exactly what
`strategy_tournament._load_returns` reads. An empty file is a valid *no-signal*
result (the harness skips the round); it is **not** a failure.

## Rules

1. **Exit 0 on success, non-zero on failure.** A missing package or a data error
   must propagate a non-zero exit so the harness surfaces it loudly — never write
   a degenerate series and exit 0 (that would masquerade as a no-edge strategy).
2. **PIT discipline.** No look-ahead: every weight on day *t* uses only data
   through *t-1* (or *t* for that day's realized return).
3. **Finite returns only.** Emit `0.0` for a flat day; the helper drops `NA`/`Inf`.
4. **Source `_common.R`** for arg parsing, PIT price loading, universe listing,
   and JSONL writing — keep each strategy to its signal logic.

## Strategies

| Script | Edge | Specialist package | Status |
|--------|------|--------------------|--------|
| `reference_xsec_reversal.R` | short-horizon cross-sectional reversal | none (base R) | shipped |
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | `urca` | shipped |
| `kalman_trend.R` | state-space local-linear-trend following | `KFAS` | shipped |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | `extRemes` | shipped |
| `garch_vol_target.R` | GARCH vol-targeted time-series momentum | `rugarch` | shipped |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | `vars` | shipped |

All six are validated against the local price cache and scored into the `rstrat`
`StrategyTournament` by `scripts/run_r_strategies.py` (weekly via
`sibyl-r-strategies.timer`). In-sample harness-scored PSR at 2026-06-01:
reversal 0.99, Kalman 0.92, cointegration 0.81, EVT 0.62, GARCH 0.35, VAR 0.39 —
the flywheel ranks them; only sustained leaders become shadow-soak eligible.

Specialist packages must be installed on the host (see
`scripts/install_r_worker_deps.sh`). When one is missing the harness reports a
loud "missing R package" failure and skips that strategy's round — it never
silently degrades to a zero score.
