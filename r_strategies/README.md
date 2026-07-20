# R Strategy Suite

R-authored continuous-PnL strategies that enter the autonomous **flywheel** as
tournament challengers. Each `*.R` is intended to be a self-contained,
point-in-time walk-forward backtest that emits a daily fractional-return series;
the Python harness scores that series into the `rstrat` `StrategyTournament`
(PSR/DSR), recomputes the leaderboard, and — best-effort — considers the winners
for auto-promotion to a `shadow_production` registry label.

**Paper / research only. Nothing here routes capital.** The `rstrat` tournament
is a *synthetic measurement domain*, not one of the seven trading domains. A
"promotion" flips a registry label that no live order path reads (the ADR-021
"$0 by construction" flywheel-honesty truth). This suite exists so R stops being
a fit-sidecar and becomes a first-class, self-scoring strategy *entrant* —
letting the flywheel rank R edges alongside everything else.

The wire contract these scripts obey lives in [`CONTRACT.md`](CONTRACT.md) — read
it before adding or editing a strategy.

> **Audit hold (2026-07-19):** the complete suite review found unresolved PIT,
> calendar/alignment, serialization, and loud-failure defects. Existing Wave-1
> return series and tournament scores are not accepted as reliable until the
> blockers in the [audit report](../docs/audits/2026-07-19-r-strategy-suite-review.md)
> are fixed and the results are regenerated.

## Components

**26 strategies** (6 original + 20 Wave-1). `_common.R` + `CONTRACT.md` are the
shared scaffold. Every non-underscore `*.R` file is discovered automatically by
the weekly runner.

| File | Edge | Specialist package |
|------|------|--------------------|
| `_common.R` | Shared helpers: arg parsing, PIT price loading (`date <= as_of`), universe listing, equal-weight market index, JSONL writing. **Source this; keep each strategy to its signal logic.** | `nanoparquet`, `jsonlite` |
| `reference_xsec_reversal.R` | Short-horizon cross-sectional reversal (the reference implementation) | none (base R) |
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | `urca` |
| `kalman_trend.R` | State-space local-linear-trend following | `KFAS` |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | `extRemes` |
| `garch_vol_target.R` | eGARCH vol-targeted time-series momentum | `rugarch` |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | `vars` |
| `hmm_regime_timing.R` | Gaussian-HMM regime risk-on/off timing | `HiddenMarkov` |
| `threshold_ar_router.R` | SETAR/LSTAR momentum-versus-reversion router | `tsDyn` |
| `tvecm_asym_pairs.R` | Threshold-VECM asymmetric cointegration pairs | `tsDyn` |
| `dcc_garch_corr_timing.R` | DCC-GARCH conditional-correlation timing | `rmgarch` |
| `wavelet_multiscale_trend.R` | MODWT multi-resolution trend | `wavelets` |
| `bsts_trend_timing.R` | Bayesian structural-time-series trend | `bsts` |
| `stochvol_timing.R` | Bayesian stochastic-volatility managed momentum | `stochvol` |
| `har_qlike_vol_managed.R` | QLIKE-fit HAR realized-volatility timing | none (base R) |
| `hurst_regime_switch.R` | Rolling-Hurst momentum-versus-reversion router | `pracma` |
| `changepoint_trend_reset.R` | PELT change-point trend and volatility reset | `changepoint` |
| `frac_diff_longmemory.R` | ARFIMA fractional-differencing forecast | `fracdiff` |
| `copula_pairs.R` | Copula mispricing-index pairs | `copula` |
| `copula_tail_hrp.R` | Copula lower-tail-dependence HRP | `copula` |
| `rmt_denoised_minvar.R` | Nonlinear-shrinkage min-variance portfolio | `nlshrink`, `quadprog` |
| `pca_residual_reversal.R` | RMT-cleaned eigenportfolio residual stat-arb | `RMTstat` |
| `transfer_entropy_leadlag.R` | Nonlinear information-flow lead-lag network | `RTransferEntropy` |
| `quantile_reg_tail.R` | Cross-sectional conditional-quantile tail alpha | `quantreg` |
| `network_centrality_xsec.R` | Graphical-lasso network peripheral tilt | `igraph`, `glasso` |
| `ou_meanreversion.R` | Ornstein-Uhlenbeck half-life mean-reversion | none (base R) |
| `ibs_mean_reversion.R` | Internal-Bar-Strength exhaustion mean-reversion | none (base R) |
| `CONTRACT.md` | The invocation/output/exit-code contract every strategy must satisfy | — |

**Wave-1 (2026-07-18)** adds the 20 price-only sleeves below the original
six: regime/change-point, volatility, decomposition/forecast, dependence, and
cross-sectional stat-arb. They deliberately broaden the challenger set; the
weekly PSR/DSR tournament is responsible for paring it.

**Backlog (panel-surfaced, not yet built):** SSA trend (`Rssa`), GAS higher-moment
(`GAS`), Markov-switching GARCH (`MSGARCH`), EMD (`EMD`), ICA residual (`fastICA`),
DTW pattern (`dtwclust`), vine copula (`VineCopula`), empirical dynamic modeling
(`rEDM`), range-based vol (Garman-Klass). Panel flagged `frac_diff`/`hurst` as
thin-edge (daily-equity long-memory ≈ 0 / noisy H); kept for BFS — the tournament
pares. See the panel notes in `docs/SESSION_LOG.md`.

## Data Flow

```
r_strategies/<strategy>.R  ──Rscript──▶  data/research/r_strategy_returns/<name>.jsonl
        │  (--as-of / --data-dir / --out)          (daily {"date","return"} JSONL)
        │
        ▼
sibyl.research.r_strategy_runner.score_r_strategy   ← the LOUD-FAIL adapter
        │  • invokes the script (900s timeout, RENV_CONFIG_AUTOLOADER_ENABLED=FALSE)
        │  • non-zero exit / missing package / timeout / <2 returns → ok=False → round SKIPPED
        │  • never scores a failed/empty run as a zero round
        ▼
scripts/run_r_strategies.py::run                    ← the weekly orchestrator
        │  • discover_strategies() — every *.R except _-prefixed helpers
        │  • score_round_for_strategy_pnl → RoundResult (ic = PSR)
        │  • StrategyTournament(domain="rstrat").record_round()
        │  • compute_leaderboard()  +  best-effort _ensure_registry_entry / auto_promote
        ▼
data/research/tournament_state_rstrat.json          ← accumulating PSR/DSR leaderboard
        │
        ▼
(auto-promote gate) ──▶ registry `shadow_production` label  ← research-only; routes NO capital
```

Driven weekly by **`deploy/systemd-user/sibyl-r-strategies.{service,timer}`**
(Sunday 03:00 UTC, after the week's price-cache ingest).

## Status

- **Correctness review is open.** The 2026-07-19 suite audit covers all 27 R
  files and currently blocks merge/promotion evidence; see
  [`docs/audits/2026-07-19-r-strategy-suite-review.md`](../docs/audits/2026-07-19-r-strategy-suite-review.md).
- **Implementation inventory:** 26 strategy scripts plus `_common.R`; all 20
  Wave-1 sleeves are ordinary discovered entrants, not a separate execution path.
- **Host readiness is explicit.** The package versions required by the complete
  suite are pinned in `scripts/install_r_worker_deps.sh`; a missing package,
  malformed output, timeout, or too-short series skips only that round loudly.
- **Runtime results are intentionally not versioned here.** Return files,
  leaderboard rounds, registry entries, and timer health are live artifacts.
  Inspect `data/research/r_strategy_returns/`,
  `data/research/tournament_state_rstrat.json`, and
  `systemctl --user status sibyl-r-strategies.timer` on the worker for their
  current state.
- **No live routing.** Even an eligible auto-promotion can only set the
  research-only `shadow_production` label; it cannot place capital.

## Operative Thresholds & Gotchas

- **Loud failure is the contract.** A missing package or a data error MUST exit
  non-zero — never write a degenerate series and exit 0 (that masquerades as a
  no-edge strategy the PSR scorer can't distinguish). `run_r_strategy` special-cases
  `"there is no package called"` into an explicit "missing R package" error.
- **`MIN_SCOREABLE_RETURNS = 2`** (`r_strategy_runner.py`) — a run with fewer
  returns is treated as *no signal* (round skipped), distinct from *failure*. An
  empty output file is a valid no-signal result, not an error.
- **PIT discipline.** Every weight on day *t* uses only data through *t-1* (or *t*
  for that day's realized return). `_common.R::rstrat_load_prices` enforces
  `date <= as_of`; don't defeat it.
- **Compute / parallelism.** Per-strategy Rscript timeout is **900s**
  (`DEFAULT_TIMEOUT_S`). R already links multi-threaded OpenBLAS on gmk, so
  matrix ops (eigen/cov/regression) fan across cores for free. For the
  *embarrassingly-parallel* inner loops — `copula_pairs`' per-pair copula fits
  (the sole strategy that overran the old 600s cap) — use
  `_common.R::rstrat_cores()` (all logical cores by default; `SIBYL_RSTRAT_CORES`
  caps it so the runner can avoid oversubscription if it ever runs strategies
  concurrently). `copula_pairs` fits its top-75 correlation-ranked candidate
  pairs in parallel via `mclapply`, THEN applies pair-disjointness to the
  survivors (not before fitting — a panel-review fix, see the wave-1 commit
  history: applying disjointness pre-fit let a failed high-corr pair wrongly
  block a lower-corr pair sharing its tickers). ~185s on gmk's real 455-ticker
  cache, well under the 900s cap. GPU (the 780M iGPU / ROCm) is **not** used —
  matrices are too small and the cost is iterative model-fitting, not big
  matmuls; the GPU is for the DL side, not R.
- **Specialist packages must be provisioned on the host** via
  [`scripts/install_r_worker_deps.sh`](../scripts/install_r_worker_deps.sh).
  It pins every package shown in the table, including Wave-1's `rmgarch`,
  `bsts`, `stochvol`, `nlshrink`, `quadprog`, and network/dependence packages.
  A host missing one skips that strategy's round loudly; it never silently degrades.
  Verify with [`scripts/verify_r_worker_libs.py`](../scripts/verify_r_worker_libs.py).
- **`nanoparquet`, not `arrow`.** `arrow`'s libarrow C++ source build is a fragile
  20–30 min provision on a fresh host; `nanoparquet` (pure C) reads the
  pyarrow-written price parquets in seconds. Do not reintroduce `arrow`.
- **Price cache is the input SoT** — `data/equities/prices/<TICKER>.parquet`
  (the `EquityDataStore` layout: `date, open, high, low, close, volume, vwap`).
  Absent on the mac dev box (0 files); populated on gmk. To dry-run locally you
  must ingest the equities price cache first.
- **`--skip-promote`** on `run_r_strategies.py` scores rounds + recomputes the
  leaderboard but skips the auto-promotion step (useful for a read-only backtest).
- **Adding a strategy:** drop `<name>.R` in this dir, `source("_common.R")`, obey
  `CONTRACT.md`, add its package to `install_r_worker_deps.sh` + the CONTRACT table.
  `discover_strategies()` picks it up automatically on the next weekly run — no
  Python change needed. Prefix helper files with `_` to exclude them.

## See Also

- [`CONTRACT.md`](CONTRACT.md) — the strategy wire contract (invocation, output, rules)
- [`docs/audits/2026-07-19-r-strategy-suite-review.md`](../docs/audits/2026-07-19-r-strategy-suite-review.md) — full-suite correctness audit and remediation order
- `src/sibyl/research/r_strategy_runner.py` — the loud-fail subprocess adapter
- `scripts/run_r_strategies.py` — the weekly orchestrator (discover → score → promote)
- `src/sibyl/research/strategy_tournament.py` — PSR/DSR `StrategyTournament`
- `deploy/systemd-user/sibyl-r-strategies.{service,timer}` — the weekly driver
- `scripts/install_r_worker_deps.sh` · `scripts/verify_r_worker_libs.py` — R package provisioning
- `docs/adr/021-measurement-first-flywheel.md` — why "shadow promotion" routes no capital
