# R strategies: correctness review and draft fixes

Reviewed on 2026-09-14 against `origin/main` at
`4213fe4cd` on branch `codex/rstrat-audit-2026-09-14`.

**Verdict:** this is a useful collection of research hypotheses, but the current
backtests do not establish a profitable, executable portfolio. The draft fixes
below improve correctness; promotion and capital allocation remain unsupported.
The [July full-suite audit](2026-07-29-r-strategy-suite-followup.md) remains the
reference for unresolved systemic defects. Its findings were rechecked against
the code, not treated as proof that a fix had shipped.

## What was reviewed

Every line of all **41 R files**: 35 scoring strategies, two benchmarks, one
shared helper, and three retired strategies. Also read the complete README and
contract, the roster, and the relevant Python invocation, cost and scoring paths.
Two independent reviewers covered the strategy families while the main reviewer
checked shared data/output behavior. This review used local package checks,
synthetic counterexamples and regression tests, not a production-data rerun.

Useful existing safeguards include a shared scaffold, explicit data cutoffs,
portfolio weights produced alongside returns, benchmark entrants, retirement
history and research-only routing. Those are good foundations. The primary gap
is proving that the recorded decisions, holdings, costs and statistical evidence
describe the same feasible experiment.

## Concrete corrections in this draft

| Finding | Consequence before correction | Draft change |
|---|---|---|
| EDM uses an unknown target when selecting embedding dimension (RSTRAT-027, critical) | Changing one future return can select a different model for the next 63 decisions. A seed-4242 probe changed E from 1 to 3. | Bound both the validation target and the data supplied to selection by the information cutoff; test future-data invariance. |
| Stale artifacts can count as fresh results (RSTRAT-029, high) | An exit-zero process that writes nothing can rescore last week's returns and weights. | Use unique staging paths, require newly emitted artifacts, validate before publication and retain previous files on calculation/validation failure. |
| Shared writers discard invalid results (RSTRAT-004/006, high) | NaN returns disappear; an infinite portfolio leg is removed; malformed dates and duplicate ticker keys can be emitted. An unnamed empty R list becomes JSON `[]`, not the required `{}`. | Validate lengths, dates, numeric values and ticker keys before opening files; preserve explicit flat books and full JSON numeric precision. Validate command-line dates, values and input-directory existence. |
| Copula pairs double the declared exposure (RSTRAT-023, high) | With +2% on the long leg and -1% on the short leg, the script reports +3%. A gross-one allocation (+50%/-50%) earns +1.5%. | Allocate half the pair budget to each leg. This corrects leverage, not missing-price policy or pair selection. |
| EVT exponential-limit formula reverses the exceedance ratio (RSTRAT-009, high) | A controlled example estimates 99% loss VaR as 14.7530% instead of 5.6677%, changing position sizing. | Correct the zero-shape expression and test continuity with the nonzero-shape formula. |
| SSA depends on an arbitrary price baseline (new, medium) | Adding 1 to every log price, equivalent to multiplying all prices by the same constant, changed long to cash on an otherwise identical history. | Express each historical window relative to its first log price before decomposition; test constant-shift and future-tail invariance. |
| ICA's diversification claim is overstated (new, medium) | Reconstructing every retained independent component cancels the ICA rotation; the residual equals fixed-rank PCA residuals. | Correct source/roster descriptions. Preserve behavior and strategy identity; a distinct ICA signal needs a separately specified experiment. |

These are implementation corrections, not optimized parameters or evidence that
the corrected strategies beat a benchmark. Historical returns from changed
strategies must be regenerated and tagged with the new code/data vintage before
being compared. This draft does not rewrite historical artifacts or live state.

## Important gaps still open

1. **Executable timing and historical membership.** `--as-of` removes data after
   a run's end date; it does not prove that each historical decision used only
   information then available. The contract requires prior-day information for
   a dated book, while several scripts use the same day's closing data. Other
   scripts add an extra delay and trade a one-day forecast one session late.
   Choose an execution convention and align features, decision time, fill price
   and realized return together. The current survivor-only stock cache also
   lacks delisted names and effective-dated historical membership.
2. **Missing prices are not zero economic returns.** Five calendar days is not
   an exchange-session calendar. Some scripts omit a halt/reopening return,
   mark held names at zero return, or redistribute their weight using today's
   availability. A held position needs an explicit mark, reopening and terminal
   loss policy; an unknowable mark should invalidate the run until resolved.
3. **Model failure can masquerade as a strategy decision.** Strict output
   validation catches invalid serialized results, but cannot detect an upstream
   `tryCatch` that already converted failure to a valid-looking zero. Several
   scripts retain old models indefinitely. Change-point detection can reset a
   prior 0.5 risk scale to 1 before confirming a successful refit. Record fit
   health and model age, and distinguish warm-up, intentional cash and failure.
4. **Risk forecasts and holdings need the right horizon.** Several strategies
   reuse tomorrow's volatility forecast for 21 or 42 sessions without updating
   the state. Reapplying fixed target percentages daily also implies daily
   rebalancing: it is different from holding the same shares until next month.
   Cost calculations based only on changes in target percentages miss that
   maintenance turnover. Borrow fees, financing and liquidity-dependent costs
   are particularly relevant to shorts, leveraged and illiquid-stock strategies.
5. **Tournament evidence is repeatedly counted.** The weekly runner defaults
   to `n_trials=1`, then the leaderboard aggregates overlapping full-history
   weekly PSRs. Repeating nearly the same backtest is not an independent new
   observation. Score a preregistered, common evaluation window with appropriate
   trial accounting and time dependence; reserve genuinely untouched data or
   forward paper observations for confirmation. Candidate additions, revisions
   and retired failures all belong in the research history.
6. **The benchmarks do not answer the intended question.** Permuting a return
   series preserves its mean, standard deviation, skew, kurtosis and sample
   count, so the current shuffled benchmark has the same PSR as its source.
   Compare timing/selection performance to a relevant matched-exposure benchmark
   and test the pairing between decisions and subsequent returns. The equal-
   weight benchmark also rebalances daily despite being called passive/costless.
7. **Economic portfolio validation is unfinished.** Fresh, finite, well-formed
   weights are insufficient: runtime validation still needs ticker membership,
   actual holdings/return reconciliation, non-flat exposure, declared leverage
   and neutral/long-only constraints. RMT, copula-HRP and IBS are long-only but
   have neutral roster metadata. Negative/unbounded cost inputs remain possible.
   The default `pit_confidence="high"` is not earned by the current data.

Further strategy-specific issues include log returns reported as fractional PnL
in the two cointegration scripts; unstable TVECM dynamics admitted as fast mean
reversion; quantile interval width called upside asymmetry; transfer entropy
predicting an index that includes the source stock; and Hurst thresholds that
call ordinary random walks trending. These require their own tested corrections
or clarified hypotheses, not parameter tuning against the current leaderboard.

## Complete file coverage

Common timing, survivor-universe and missing-price limitations apply throughout.
“Corrected” below refers only to the named issue, not approval of the strategy.

| File | Assessment / remaining work |
|---|---|
| `_common.R` | Corrected wire validation/precision; calendar gaps, survivor membership, invalid-data filtering and missing held-name marks remain. |
| `amihud_illiquidity_xsec.R` | Ratio matches stated illiquidity tilt. Same-close features, zero marks, implicit daily target maintenance and illiquidity-sensitive costs remain. |
| `bsts_trend_timing.R` | Historical fit window and predictive probability coherent. Stale one-step forecast, limited posterior draws and failure handling remain; specialist package absent locally. |
| `changepoint_trend_reset.R` | PELT boundary and variance API checked. Extra lag and risk-increasing failed-refit state reset remain. |
| `cointegration_basket.R` | Log-return PnL approximation, compressed intersection calendar, omitted final/flat blocks and pair selection/concentration remain. |
| `copula_pairs.R` | Corrected doubled gross exposure. Realization-day reallocation, failed-fit handling and tradable-spread evidence remain. |
| `copula_tail_hrp.R` | HRP arithmetic coherent. Long-only metadata, realized-day membership, stale fits and daily target maintenance remain. |
| `dcc_garch_corr_timing.R` | Historical liquidity ranking partly improved. Future-history eligibility, extra lag, stale risk forecast and failed fits remain; specialist package absent locally. |
| `dollar_volume_reversal.R` | Signed reversal/volume product matches stated hypothesis. Same-close information, weak recent-volume coverage and zero marks remain. |
| `dtw_pattern.R` | Candidate features/labels overlap the query; same-close decisions and target maintenance remain. When valid neighbors are fewer than k, every candidate is used and distances no longer select outcomes. |
| `edm_nonlinear.R` | Corrected embedding-selection future target. Forecast/earnings alignment, failure handling, warm-up and shared membership remain. |
| `emd_multiscale.R` | Historical decomposition coherent. Price-above-smoothed-level rule stays flat on a perfectly monotonic trend; endpoint and failed-fit behavior need validation. |
| `evt_tail_managed.R` | Corrected zero-shape tail quantile. Extra lag, stale risk estimates and failed-fit handling remain. |
| `frac_diff_longmemory.R` | Fractional-weight recurrence sound. Transform inversion and one convolution term are missing; transformed-level sign is not next-return sign; extra lag remains. |
| `garch_vol_target.R` | Convergence and positive-sigma gates exist. Extra lag, stale forecast, up to 3x gross/short exposure and unseeded hybrid-solver fallback remain. |
| `har_qlike_vol_managed.R` | QLIKE objective and target chronology coherent. Mean individual-stock variance differs from basket variance; fallback changes scale, overnight risk omitted, convergence unchecked. |
| `hmm_regime_timing.R` | Installed filtering API and variance-based state labels work. Present filtered state differs from next predictive state; stale fits/convergence and first-day omission remain. |
| `hurst_regime_switch.R` | Historical rolling slices. Hurst on integrated levels and uncalibrated thresholds classify random walks as trends; extra lag remains. |
| `ibs_mean_reversion.R` | Directional long-only strategy despite neutral metadata; potentially one-name concentration, ungapped returns and realized-day denominator remain. |
| `ica_residual_xsec.R` | Corrected ICA/PCA description. Actual fixed-rank residual hypothesis needs matched ablation; missing marks and omitted cash transitions remain. |
| `kalman_trend.R` | Actual KFAS probe confirms historical filtered states are future-invariant. Optimizer gate and first eligible OOS return omission remain. |
| `msgarch_regime.R` | Installed regime-probability array/API and parameter-based labels checked. Frozen 42-session exposure, failed fits and insufficient regime separation remain. |
| `network_centrality_xsec.R` | Precision-to-partial-correlation conversion coherent. Demeaning can reverse intended signs; stale fits, zero marks and daily maintenance remain. |
| `null_equal_weight.R` | Always-long market reference, not a timing skill test. Daily changing weights/membership contradict passive zero-cost characterization. |
| `null_shuffled.R` | Deterministic per vintage, but permutation preserves the current PSR statistic exactly; does not establish a timing false-positive floor. |
| `ou_meanreversion.R` | AR(1) fit rejects invalid parameters. Realized-day eligibility and demeaning can alter intended trades; single-price stationarity needs evidence. |
| `quantile_reg_tail.R` | Buys interval width, not asymmetry; crossed/stale mixed fits, ungapped returns and realized-day membership remain. |
| `range_vol_timing.R` | Historical risk lookup and capped long-only exposure. Raw overnight gaps, zero-vol full exposure and individual-versus-basket risk mismatch remain. |
| `reference_xsec_reversal.R` | Prior-return eligibility coherent. Missing held returns become zero; degenerate dates omit explicit exits and cost transitions. |
| `rmt_denoised_minvar.R` | QP constraints coherent. Daily target reapplication differs from fixed holdings; stale fits, zero marks and long-only metadata remain. |
| `ssa_trend.R` | Corrected arbitrary log-price origin dependence. Endpoint model choice, stale fits, warm-up and shared book timing remain. |
| `stochvol_timing.R` | Log-vol to SD transform coherent. Last-state versus predictive-state quantity, unseeded MCMC, stale forecast and extra lag remain; package absent locally. |
| `tail_damped_vol_target.R` | Student-t sigma annualization, convergence and fallback seed coherent. Tail ramp is a hypothesis; stale sizing, cash/failure distinction and shared book timing remain. |
| `transfer_entropy_leadlag.R` | Source stock remains inside the target index; intersection calendar, failed dates and statistical significance need correction. |
| `tvecm_asym_pairs.R` | Installed coefficient fields checked. Stability test, log-return PnL, partial/flat blocks and active-pair-only budget remain. |
| `var_leadlag.R` | Historical windows and simple-return PnL coherent. Nonneutral sign book, own-lag contribution, omitted failed dates and survivor/intersection selection remain. |
| `volume_price_confirm.R` | Confirm/fade rule matches stated hypothesis. Same-close input, weak recent-volume coverage, zero marks and daily target maintenance remain. |
| `vwap_pressure.R` | Positive VWAP filter exists. Missing exit rows, implausible prices, recent coverage, same-close decisions and zero marks remain. |
| `retired/pca_residual_reversal.R` | Archived: factor-zero filling, incomplete factor neutrality and contemporaneous selection remain; relative helper path broken when invoked directly. |
| `retired/threshold_ar_router.R` | Archived: fresh lags with frozen coefficients are coherent; stale fit/first-day issues and broken relative helper path remain. |
| `retired/wavelet_multiscale_trend.R` | Archived: periodic endpoint artifacts, first-day omission and broken relative helper path remain. |

## Reproducible evidence and limits

- Baseline focused runner/roster/promotion/discovery tests: `45 passed`.
- Shared R contract regression tests: `31 failed, 1 passed` before the fixes;
  `32 passed` after. Tests execute `_common.R`, not a duplicate implementation.
- Final changed-area research suite: **1,916 passed, 1 xfailed**. The expected
  failure is not a newly introduced failure.
- Separate R behavior/reconciliation and roster-script checks: **96 passed**;
  focused runner/roster/promotion/discovery checks: **74 passed**. These groups
  overlap the research suite and are not additional independent observations.
- All **41 R files parse**. Ruff lint/format, mypy for the changed runner, roster
  synchronization and `git diff --check` pass.
- `just pre-push` passed its test, lint, configuration, provenance, wiring and
  other drift checks, then stopped at documentation coverage for the unrelated
  `src/sibyl/domains/nfl/season_week.py`. The same command-level documentation
  failure reproduces in the original checkout, and the relevant NFL and
  coverage-check files have no diff against `origin/main`. This draft does not
  fix that unrelated baseline defect or claim the full pre-push check is green.
  The remaining module-map, workflow, session-guard (**90 passed**), deployment
  smoke-path and legacy-plan checks were run separately and pass. No OCaml build
  was run for this R/Python-only change.
- R 4.5.1 is installed. Specialist availability varies: `bsts`, `stochvol`,
  `rmgarch`, `copula`, `nlshrink` and `RTransferEntropy` were absent in the
  reviewers' checks. Package-missing strategy pipelines were not fully executed.
- Synthetic arithmetic and causality probes do not establish investment edge.
  No production cache refresh, full historical rerun, registry change, deployment
  or merge is part of this review.

For the ICA identity, a seed-51 126x30 Student-t matrix and fastICA 1.2.7 gave
`max(abs(K %*% W %*% A - V5 %*% t(V5))) = 2.05e-15`; out-of-sample residuals
differed by only `3.11e-15`. This is an algebraic inference confirmed numerically,
consistent with the [fastICA manual's description of K](https://cran.r-project.org/web/packages/fastICA/fastICA.pdf).
The [rEDM parameter documentation](https://sugiharalab.github.io/EDM_Documentation/parameters/)
defines prediction horizons and ranges; the new leakage tests exercise the
strategy's use of those parameters. The
[jsonlite manual](https://cran.r-project.org/web/packages/jsonlite/jsonlite.pdf)
documents `digits=NA`, used by the corrected writers.

The next research step is a common, executable accounting/data contract and
matched simple baselines, followed by a frozen evaluation protocol. Adding more
model families before that would expand the number of experiments without
resolving how to tell a useful result from a measurement artifact.

Documentation drift also exists outside this scope: root `AGENTS.md` calls
PR #1205 both merged and in-flight in different sections and retains older
equities metric/promotion descriptions than `CLAUDE.md`. Those operational facts
need their owning documentation sync; they are not evidence about current live
state and were not used to validate these strategies.
