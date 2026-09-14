# R strategy contract

This file records the root-level legacy continuous-PnL contract. The Python
harness `sibyl.research.r_strategy_runner` invokes each script and may score its
output into the historical `rstrat` leaderboard.

This is **exploratory research only**. Nothing here routes capital, and automatic
promotion is refused both in `scripts/run_r_strategies.py` and at the generic
`rstrat` tournament-domain boundary, regardless of score or caller request.
Existing registry labels are preserved rather than retroactively migrated.

The separately validated references under `strict/` do not implement this
gross-return JSONL contract and are not discovered by the legacy runner. They
emit target decisions for the shared Python accounting engine described in
[`src/sibyl/research/r_backtest/README.md`](../src/sibyl/research/r_backtest/README.md).
Strict output is also permanently research-only and non-promotable.

> **Current compliance status (2026-09-14): still blocked.** This document is the
> normative contract, but the current implementation does not satisfy every
> rule below. The [September correctness revision](../docs/audits/2026-09-14-r-strategy-correctness-review.md)
> fixes selected implementation defects and validates fresh output schemas.
> See that report and the
> [full-suite follow-up audit](../docs/audits/2026-07-29-r-strategy-suite-followup.md)
> before relying on PIT, weights, PSR/DSR, or promotion claims.

## Invocation

```
Rscript <strategy>.R --as-of YYYY-MM-DD --data-dir <prices_dir> --out <returns.jsonl>
```

- `--as-of` — point-in-time cutoff. The backtest must use **no data after this
  date** (the helpers' `rstrat_load_prices` enforces `date <= as_of`).
- `--data-dir` — directory of `<TICKER>.parquet` files with columns
  `date, open, high, low, close, volume, vwap` (the `EquityDataStore` layout).
  `rstrat_load_ohlcv` surfaces `vwap` (default `NA_real_` when absent from the
  parquet, mirroring the `volume` default — wave-2 P1 T17); prior to T17 the
  loader ignored the column even though it was already part of this layout.
  The directory must exist and be readable; required columns and minimum
  coverage must be validated before strategy logic.
- `--out` — path to write the result.

## Output

JSONL — one line per day, ascending:

```
{"date": "2024-01-03", "return": 0.0012}
{"date": "2024-01-04", "return": -0.0007}
```

`return` is the strategy's **daily fractional gross** portfolio return. The
Python runner applies the pre-registered cost model before scoring. This is what
`strategy_tournament._load_returns` reads. An empty file is a valid *no-signal*
result only when the strategy genuinely has no post-warm-up signal. It must not
be used to hide input, schema, package-API, or model-fit failure.

Dates must be valid, unique, and strictly ascending. Returns must be finite and
serialized without material rounding (`jsonlite::toJSON(..., digits = NA)`).
Length mismatches, duplicate/out-of-order dates, and non-finite values are
failures, not rows to filter away.

## Output v2 — target weights (wave-2)

An optional second output, the sleeve's held book, so the flywheel can verify
*what was actually traded* instead of trusting the return series on faith:

```
Rscript <strategy>.R --as-of YYYY-MM-DD --data-dir <prices_dir> \
  --out <returns.jsonl> --weights-out <weights.jsonl>
```

`--weights-out` is **optional** — its absence is backward-compatible (old
invocations, and sleeves that haven't been retrofitted yet, are unaffected;
`rstrat_parse_args()$weights_out` is `NULL` when the flag is not passed).

JSONL — one line per rebalance date, ascending:

```
{"date": "2024-01-03", "weights": {"AAPL": 0.12, "MSFT": -0.12}}
{"date": "2024-01-04", "weights": {"AAPL": 0.08, "MSFT": -0.08, "GOOG": 0.04}}
```

`weights[t]` is the book **HELD OVER the return interval ending at the next
emitted return date** — i.e.

```
return[t+1] = Σ_i weights[t][i] × asset_return_i[t+1]        (gross)
```

**Same-pass invariant.** Weights and returns MUST be produced from the same
signal vector in the same script pass — capture the exact weight vector the
return sum already consumes, in place, as it is computed. Emitting weights
from a second/reconstructed code path (a separate refit, a recomputation from
the return series, etc.) is **forbidden**: it can silently drift from what was
actually used to realize the return, defeating the entire point of this
output.

**Historical promotion prerequisite.** Wave-2 required weights emission before
the then-existing promotion gate could consider a sleeve. That gate is now
contained: no legacy R sleeve is auto-promotion eligible. `roster.toml` still
marks retrofitted sleeves with `weights = true` for exploratory validation.

Presence is not validation. Historically, a run also needed validated weight
dates, finiteness, ticker keys, declared book and leverage constraints,
non-flat exposure, return-date alignment, and the same-pass reconciliation
equation above. The legacy runner does not yet enforce all of those checks.
They remain useful research-quality prerequisites, but satisfying them cannot
bypass the current unconditional automatic-promotion refusal.

**Book convention** (also declared per-sleeve in `roster.toml`'s `book` field):
- `neutral` — either an explicit flat book, or a dollar-neutral book with
  `Σw = 0` and `Σ|w| = 1` (gross-normalized, e.g. via
  `rstrat_neutralize_weights`).
- `long_only` — `Σw ∈ [0, 1]` (no shorts, at most fully invested).

Non-finite weights are a run failure. A date with an intentionally flat book may
write `weights: {}`, but the writer must not turn invalid weights into an
apparently valid flat decision. The shared writer now rejects invalid values
and ticker keys before opening the output file. Schema validation does not yet
enforce the economic book and reconciliation requirements above.

## Rules

1. **Exit 0 on success, non-zero on failure.** A missing package or a data error
   must propagate a non-zero exit so the harness surfaces it loudly — never write
   a degenerate series and exit 0 (that would masquerade as a no-edge strategy).
2. **PIT discipline.** No look-ahead: every weight on day *t* uses only data
   through *t-1* (or *t* for that day's realized return).
3. **Finite returns only.** Emit `0.0` for a genuine flat day. Reject `NA`/`Inf`
   and invalid lengths/dates; never silently drop them.
4. **Source `_common.R`** and use its helpers — keep each strategy to its
   signal logic. In particular (2026-07-21 consolidation): daily returns come
   from `rstrat_load_returns` / `rstrat_panel` (`date <= as_of` and the temporary
   five-calendar-day gap heuristic — not a complete PIT/session guarantee —
   never hand-roll `diff(close)/head(close,-1)`, each copy re-derives the
   multi-day-gap splice bug); OHLCV reads go through `rstrat_load_ohlcv` (the
   single `date <= as_of` + bar-sanity boundary); wide matrices through
   `rstrat_panel`/`rstrat_align`; dollar-neutral books through
   `rstrat_neutralize_weights`; AR(1)/OU fits through `rstrat_fit_ar1`;
   MP edges through `rstrat_mp_edge`; GK variance through `rstrat_gk_var`.
5. **Session calendar and held-name marks.** Form daily returns only across
   adjacent canonical exchange sessions. The current
   `GAP_MAX_CAL_DAYS = 5` rule is a temporary heuristic, not compliance: it
   accepts missing weekdays and does not define stale marks, delistings, or
   terminal returns for held names.

## Null sleeves (wave-2)

Not every entrant is a strategy. `roster.toml` rows with `kind = "null"`
(`null_equal_weight.R`, `null_shuffled.R`) obey this same output contract —
same invocation, same daily-fractional-return JSONL — but are **returns-only,
never promoted**: they were intended to anchor multiple-testing/null controls,
not to win. The current per-run rstrat PSR still uses `n_trials=1`, and the
permutation-invariant scorer makes the shuffled null ineffective for that
purpose; see RSTRAT-031/RSTRAT-038. `_maybe_auto_promote`
pre-filters on `kind != "strategy"` before a round ever reaches the DSR/streak
gate, so a null can never be auto-promoted regardless of its scored PSR. A
new `kind = "null"` (or `"meta"`) entrant should follow the same convention:
satisfy the wire contract, skip weights emission (no book to verify), and
rely on `roster.toml`'s `kind` field — not a special case in the harness — to
stay permanently promotion-ineligible.

## Strategies

### Original suite (shipped)

| Script | Edge | Specialist package |
|--------|------|--------------------|
| `reference_xsec_reversal.R` | short-horizon cross-sectional reversal | none (base R) |
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | `urca` |
| `kalman_trend.R` | state-space local-linear-trend following | `KFAS` |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | `extRemes` |
| `garch_vol_target.R` | GARCH vol-targeted time-series momentum | `rugarch` |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | `vars` |

### Wave-1 expansion (2026-07-18, research→code from `research/` digests + panel)

Twenty new price-only sleeves, deliberately built BROAD ("more is better; the
tournament pares"). They were previously smoke-tested and reviewed during
shipping, but the 2026-07-29 follow-up found unresolved PIT, alignment,
failure-semantics, and strategy-math defects. Do not treat this table or prior
PSR/DSR output as current correctness approval.

| Script | Edge | Specialist package |
|--------|------|--------------------|
| `hmm_regime_timing.R` | discrete Gaussian-HMM regime risk-on/off index timing | `HiddenMarkov` |
| `threshold_ar_router.R` | SETAR/LSTAR observable-threshold momentum/reversion router | `tsDyn` |
| `tvecm_asym_pairs.R` | threshold-VECM asymmetric cointegration pairs | `tsDyn` |
| `dcc_garch_corr_timing.R` | DCC-GARCH conditional-correlation risk-on/off | `rmgarch` |
| `wavelet_multiscale_trend.R` | MODWT scale-separated multi-resolution trend | `wavelets` |
| `bsts_trend_timing.R` | Bayesian structural time-series trend | `bsts` |
| `stochvol_timing.R` | Bayesian stochastic-volatility vol-managed momentum | `stochvol` |
| `har_qlike_vol_managed.R` | QLIKE-fit HAR realized-vol vol-managed timing | none (base R) |
| `hurst_regime_switch.R` | rolling-Hurst momentum-vs-mean-reversion router | `pracma` |
| `changepoint_trend_reset.R` | PELT change-point trend/vol regime reset | `changepoint` |
| `frac_diff_longmemory.R` | ARFIMA fractional-differencing long-memory forecast | `fracdiff` |
| `copula_pairs.R` | copula mispricing-index pairs (nonlinear/tail dependence) | `copula` |
| `copula_tail_hrp.R` | HRP clustered on copula lower-tail-dependence distance | `copula` |
| `rmt_denoised_minvar.R` | Marčenko-Pastur/nonlinear-shrinkage min-variance | `nlshrink`, `quadprog` |
| `pca_residual_reversal.R` | Avellaneda-Lee RMT-cleaned eigenportfolio residual stat-arb | `RMTstat` |
| `transfer_entropy_leadlag.R` | nonlinear information-flow lead-lag network | `RTransferEntropy` |
| `quantile_reg_tail.R` | cross-sectional conditional-quantile (tail) alpha | `quantreg` |
| `network_centrality_xsec.R` | graphical-lasso correlation-network peripheral tilt | `igraph`, `glasso` |
| `ou_meanreversion.R` | Ornstein-Uhlenbeck half-life single-name mean-reversion | none (base R) |
| `ibs_mean_reversion.R` | Internal Bar Strength intra-bar exhaustion mean-reversion | none (base R) |

`threshold_ar_router.R`, `wavelet_multiscale_trend.R`, and
`pca_residual_reversal.R` are now under `retired/` and are not discovered or
scored. Their rows remain here only as Wave-1 shipping history.

### Wave-2 Phase 1 expansion (2026-07-24, breadth — see `r_strategies/README.md` for the panel/design-review narrative)

Contract-v2 from day one (weights emission required, `book`/`cost_bps`/
`timeout_s` declared in `roster.toml`), on the Phase-0 scaffold.
The table records intended designs. The current audit found implementation
disagreements in EDM, DTW, the scaled-EW helper, and the OHLCV/cross-sectional
sleeves; stated `t-1` windows are not automatically verified by this prose.

| Script | Edge | Specialist package |
|--------|------|--------------------|
| `range_vol_timing.R` | range-vol (Yang-Zhang)-managed momentum, scaled-EW book (`rstrat_scaled_ew_book`) | none (base R) |
| `ssa_trend.R` | SSA eigentriple-reconstruction trend-slope timing, scaled-EW book (`rstrat_scaled_ew_book`) | `Rssa` |
| `tail_damped_vol_target.R` | GARCH-t vol target damped by conditional tail thickness (fitted Student-t df), scaled-EW book (`rstrat_scaled_ew_book`) | `rugarch` (already wave-1-pinned) |
| `msgarch_regime.R` | 2-regime Markov-switching GARCH low-vol-regime filtered probability x momentum timing, scaled-EW book (`rstrat_scaled_ew_book`) | `MSGARCH` |
| `emd_multiscale.R` | EMD (empirical mode decomposition) trend extraction — residue + last/lowest-frequency IMF vs log-price timing, scaled-EW book (`rstrat_scaled_ew_book`) | `EMD` |
| `ica_residual_xsec.R` | Fixed-rank PCA-equivalent residual reversal via fastICA — full-component reconstruction cancels the ICA rotation; frozen-basis (mu/K/W/A) out-of-sample projection between 21-bar refits, neutralized book | `fastICA` |
| `dtw_pattern.R` | per-name DTW nearest-neighbor pattern continuation — z-normalized 20-bar query vs that name's own historical windows (stride 5, lookback 504, restricted to windows ending ≤ t−6), k=25-NN mean forward return, 5-bar-refit book carried + re-emitted daily, neutralized book (`rstrat_neutralize_weights`) | `dtwclust` |
| `edm_nonlinear.R` | empirical dynamic modeling — Takens-embedding simplex-projection nonlinear one-step forecast on index returns (E=1..8 search every 63 bars, frozen-E daily forecast batched into one `Simplex` call per cycle, `lib` fixed at the cycle's earliest anchor — PIT-asserted to exclude every pred target row), scaled-EW book (`rstrat_scaled_ew_book`) | `rEDM` |
| `amihud_illiquidity_xsec.R` | Amihud (2002) illiquidity-premium tilt — rolling 63-bar mean of `\|ret\|/(close×volume)` (window ending t−1, >=42-of-63 valid-bar floor per name else excluded that rebalance), cross-sectional `zscore(log(amihud))`, 21-bar-refit book carried + re-emitted daily, neutralized book (`rstrat_neutralize_weights`, long illiquid/short liquid) | none (base R) |
| `volume_price_confirm.R` | volume-confirmed momentum continuation — 21-bar cumulative return (t−22, t−1] × sign of trailing-21-bar dollar-volume mean vs that name's own trailing-63-bar dollar-volume mean/sd (both windows ending t−1, >=21-of-21 momentum floor + >=42-of-63 dollar-volume floor per name else excluded that rebalance), confirmed moves (z>0) keep full momentum, unconfirmed (z<=0) faded ×(−0.5), 5-bar-refit book carried + re-emitted daily, neutralized book (`rstrat_neutralize_weights`) | none (base R) |
| `dollar_volume_reversal.R` | Campbell-Grossman-Wang high-volume reversal — literal `-ret_5d × dollar_vol_z_5d` (5-bar cumulative return over (t−6, t−1] × trailing-5-bar dollar-volume mean vs that name's own trailing-63-bar dollar-volume mean/sd, both windows ending t−1, >=5-of-5 return floor + >=42-of-63 dollar-volume floor per name else excluded that rebalance), no sign gate — high-volume moves revert, low-volume moves drift by construction — book recomputed FRESH every day (no refit/carry cadence, daily rebalance), neutralized book (`rstrat_neutralize_weights`) | none (base R) |
| `vwap_pressure.R` | VWAP-pressure continuation — per-bar `(close−vwap)/vwap`, cross-sectional zscore of the trailing 5-bar mean pressure (window ending t−1) over names clearing a LOUD >=80%-of-63-bar finite-AND-positive vwap coverage floor (vwap<=0 treated as missing), 5-bar-refit book carried + re-emitted daily, neutralized book (`rstrat_neutralize_weights`); <20 coverage-gated survivors on a refit is an ABSENT day (no weights row, no return row — a deliberate deviation from the wave's other carried-book sleeves' empty-book-realizes-0 convention, since real vwap coverage is unverified) | none (base R); companion `_common.R::rstrat_load_ohlcv` extension surfaces `vwap` (previously ignored despite being named in this file's own data-layout line above) |

Current implementation deviations from those intended descriptions include:
DTW's same-day query and overlapping analogs, same-day membership in all six
scaled-EW timing sleeves, same-day close
features in the five investable OHLCV/cross-sectional sleeves, and fail-open
missing-data/model behavior. EDM's future validation target is corrected in the
September revision; its forecast/return alignment remains a separate issue.
The September and July audits distinguish corrected defects from open findings.

Scoring-window convention: wave-2 timing sleeves emit exact-0 returns through
their warmup (continuous series from panel start); wave-1 sleeves emit from
first-active-date (variable n). Zero-padding DEFLATES per-period Sharpe while
raising n — conservative, but the two conventions are not directly
comparable; noted for the tournament reader.

The current weekly scorer also records nested full-history PSRs with
`n_trials=1` and later treats weekly PSR snapshots as independent leaderboard
observations. This statistical path must be corrected before tournament output
is promotion evidence.

All strategies are scored into the `rstrat` `StrategyTournament` by
`scripts/run_r_strategies.py` (weekly via `sibyl-r-strategies.timer`) — the
flywheel ranks them; only sustained leaders become shadow-soak eligible.
Promotion should remain held while the current audit blockers are open.

Specialist packages must be installed on the host (see
`scripts/install_r_worker_deps.sh`). When one is missing the harness reports a
loud "missing R package" failure and skips that strategy's round — it never
silently degrades for a top-level missing package. Internal fit/API failures in
many scripts are still caught and can become zero or stale output; that is a
known contract violation. (`depmixS4`, the original HMM engine, was
archived off CRAN; `hmm_regime_timing.R` uses `HiddenMarkov` — identical
Gaussian-HMM / Baum-Welch / filtered-posterior math.)
