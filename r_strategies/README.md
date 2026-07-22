# R Strategy Suite

R-authored continuous-PnL strategies that enter the autonomous **flywheel** as
tournament challengers. Each `*.R` is a self-contained, point-in-time
walk-forward backtest that emits a daily fractional-return series; the Python
harness scores that series into the `rstrat` `StrategyTournament` (PSR/DSR),
recomputes the leaderboard, and — best-effort — considers the winners for
auto-promotion to a `shadow_production` registry label.

**Paper / research only. Nothing here routes capital.** The `rstrat` tournament
is a *synthetic measurement domain*, not one of the seven trading domains. A
"promotion" flips a registry label that no live order path reads (the ADR-021
"$0 by construction" flywheel-honesty truth). This suite exists so R stops being
a fit-sidecar and becomes a first-class, self-scoring strategy *entrant* —
letting the flywheel rank R edges alongside everything else.

The wire contract these scripts obey lives in [`CONTRACT.md`](CONTRACT.md) — read
it before adding or editing a strategy.

## Components

**26 strategies** (6 original + 20 Wave-1). `_common.R` + `CONTRACT.md` are the
shared scaffold; the full per-file edge/package table lives in
[`CONTRACT.md`](CONTRACT.md#strategies).

| File | Edge | Specialist package |
|------|------|--------------------|
| `_common.R` | Shared helpers (2026-07-21 consolidation): arg parsing (loud `--as-of`/`--out`), PIT price/return/OHLCV loading (`rstrat_load_prices`/`rstrat_load_returns`/`rstrat_load_ohlcv` — the SINGLE `date <= as_of` + halt-gap boundary), wide-panel builders (`rstrat_panel`/`rstrat_align`), market index (coverage-floored), PIT universe cap (`rstrat_cap_by_history`/`rstrat_selection_date`), book weights (`rstrat_neutralize_weights`), AR(1)/OU (`rstrat_fit_ar1`), MP edge (`rstrat_mp_edge`), GK variance (`rstrat_gk_var`), worker count (`rstrat_cores`), JSONL writing. **Source this; keep each strategy to its signal logic — never hand-roll these.** | `nanoparquet`, `jsonlite` |
| `reference_xsec_reversal.R` | Short-horizon cross-sectional reversal (the reference implementation) | none (base R) |
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | `urca` |
| `kalman_trend.R` | State-space local-linear-trend following | `KFAS` |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | `extRemes` |
| `garch_vol_target.R` | eGARCH vol-targeted time-series momentum | `rugarch` |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | `vars` |
| `CONTRACT.md` | The invocation/output/exit-code contract every strategy must satisfy | — |

**Wave-1 (2026-07-18) — 20 new price-only sleeves** (research→code from the
`research/` digests + a full expert-panel consult), by theme:

- **Regime / change-point:** `hmm_regime_timing` (`HiddenMarkov`), `threshold_ar_router` (`tsDyn`), `changepoint_trend_reset` (`changepoint`), `hurst_regime_switch` (`pracma`)
- **Volatility:** `dcc_garch_corr_timing` (`rmgarch`), `stochvol_timing` (`stochvol`), `har_qlike_vol_managed` (base R)
- **Decomposition / forecast:** `wavelet_multiscale_trend` (`wavelets`), `bsts_trend_timing` (`bsts`), `frac_diff_longmemory` (`fracdiff`)
- **Pairs / cointegration / dependence:** `copula_pairs` (`copula`), `tvecm_asym_pairs` (`tsDyn`), `copula_tail_hrp` (`copula`)
- **Cross-sectional stat-arb / factor:** `pca_residual_reversal` (`RMTstat`), `rmt_denoised_minvar` (`nlshrink`), `quantile_reg_tail` (`quantreg`), `network_centrality_xsec` (`igraph`/`glasso`), `transfer_entropy_leadlag` (`RTransferEntropy`), `ou_meanreversion` (base R), `ibs_mean_reversion` (base R)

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

## Status (2026-07-21)

- **Wave-1 expansion (2026-07-18): +20 price-only sleeves → 26 total.** Built
  BFS-style (research→code from `research/` digests + a full expert-panel consult);
  all 20 PIT-verified (adversarial per-file review) + smoke-tested (12 run clean on
  the local synthetic panel; the 8 package-heavy ones run on gmk against the real
  455-ticker cache). Packages provisioned on gmk + pinned in
  `scripts/install_r_worker_deps.sh`. `depmixS4` (archived off CRAN) → `HiddenMarkov`.
- **Original suite shipped & stable.** #1036 (harness + contract + reference) →
  #1037 (the four specialists + tournament runner) → #1045 (read parquet via
  `nanoparquet`, not `arrow`) → #1098 (auto-promote winners to shadow).
- **Review remediation + consolidation (2026-07-21, #1419/#1420/#1423/#1424).** An
  8-angle local review found a systemic selection-level PIT leak (universe caps
  ranked through `--as-of` = survivorship selection) — fixed via
  `rstrat_cap_by_history`/`rstrat_selection_date`. Two live-caught bugs: the
  tournament's `max_active` roster cap crashed on the 26-strategy run (now sized
  to the discovered suite); a "CI flake" was a real `TradeExecutor` bug (the
  exit-requote cooldown's `monotonic()` 0.0-sentinel suppressed the first
  requote after every reboot — fixed fleet-wide). Consolidation: nine shared
  `_common.R` helpers replaced ~30 divergent per-file copies, a halt-gap guard
  (>5 calendar-day gaps dropped, not booked as 1-day returns), and dcc/TE
  refit-window parallelization (`mclapply`, 33s→8s / 92s→15s on gmk).
- **Live on gmk, 26-strategy roster.** `sibyl-r-strategies.timer` `enabled` +
  `active`, `TimeoutStartSec=25200` (sized for 26 sequential strategies).
  **Post-consolidation round (2026-07-22) scored PSRs bit-identical to
  pre-consolidation for every deterministic strategy** — the regression proof:
  `kalman_trend 0.9554` · `ibs_mean_reversion 0.9932` ·
  `dcc_garch_corr_timing 0.9773` · `hmm_regime_timing 0.9510` ·
  `quantile_reg_tail 0.9431` ·
  `reference_xsec_reversal 0.9378` · `rmt_denoised_minvar 0.9368` ·
  `copula_tail_hrp 0.9072` · `frac_diff_longmemory 0.7893` ·
  `network_centrality_xsec 0.7116` · `evt_tail_managed 0.7108` ·
  `hurst_regime_switch 0.6448` · `cointegration_basket 0.5507` ·
  `transfer_entropy_leadlag 0.5463` · `var_leadlag 0.4922` ·
  `garch_vol_target 0.4853` · `tvecm_asym_pairs 0.4261` ·
  `har_qlike_vol_managed 0.4241` · `changepoint_trend_reset 0.3860` ·
  `threshold_ar_router 0.1832` · `wavelet_multiscale_trend 0.1176` ·
  `pca_residual_reversal 0.0933` (bsts/stochvol/ou moved within MCMC sampling
  noise / the intended AR(1)-convention unification).
- **`copula_pairs` has 0 rounds so far** — timed out (900s cap) on both
  post-deploy runs purely from CPU contention with the deploy's own
  51-daemon post-merge restart (170–186s on a quiet box); the next Sunday
  03:00 UTC idle run scores it. No code change needed.
- **No promotions yet.** The tournament is accumulating rounds with the DSR
  multiple-testing correction now honestly sized to the 26-strategy roster
  (`n_trials` raised accordingly) — no strategy has cleared the strict
  shadow-soak gate yet (and a promotion would only flip a research label
  regardless — see the honesty-layer framing at the top of this README).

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
- **Halt-gap guard (2026-07-21).** The shared return loaders drop any "daily"
  return spanning > `GAP_MAX_CAL_DAYS = 5` calendar days between available rows —
  a halt/gap reopen move booked as a 1-day return is the classic short-horizon
  reversal-Sharpe inflator (review finding). All 26 strategies inherit this via
  `rstrat_load_returns`/`rstrat_panel`/`rstrat_market_index`.
- **Scaffold is consolidated — don't fork it back.** The wide [date × ticker]
  matrix, OHLCV loading, dollar-neutral weights, AR(1)/MP-edge/GK math each had
  2–13 divergent per-file copies before 2026-07-21 (each copy could drift
  PIT-wrong independently). They now live once in `_common.R`; a new strategy
  that hand-rolls any of them should be rejected in review. `dcc` and
  `transfer_entropy` additionally fan their refit windows across
  `rstrat_cores()` via `mclapply` (each refit is a pure function of its own
  strictly-prior window; carry-forward state is replayed sequentially).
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
  [`scripts/install_r_worker_deps.sh`](../scripts/install_r_worker_deps.sh) — the
  script's `versions` vector is the SoT (26 pinned packages as of wave-1: the
  original `urca`/`extRemes`/`KFAS`/`vars`/`rugarch`/`nanoparquet` set plus the 16
  wave-1 additions incl. `wavelets`). A host missing one skips that strategy's
  round loudly; it never silently degrades.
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
- `src/sibyl/research/r_strategy_runner.py` — the loud-fail subprocess adapter
- `scripts/run_r_strategies.py` — the weekly orchestrator (discover → score → promote)
- `src/sibyl/research/strategy_tournament.py` — PSR/DSR `StrategyTournament`
- `deploy/systemd-user/sibyl-r-strategies.{service,timer}` — the weekly driver
- `scripts/install_r_worker_deps.sh` · `scripts/verify_r_worker_libs.py` — R package provisioning
- `docs/adr/021-measurement-first-flywheel.md` — why "shadow promotion" routes no capital
