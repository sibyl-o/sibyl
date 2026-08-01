# R Strategy Suite Code Review

> **Historical record.** This audit describes the suite at the 2026-07-19 base.
> PR #1416 was later closed without merge, and subsequent remediation, Wave-2,
> and retirement changes materially changed the tree. Use the
> [2026-07-29 follow-up audit](2026-07-29-r-strategy-suite-followup.md) for the
> current merge status and the reconciliation of RSTRAT-001 through RSTRAT-026.

- **Date:** 2026-07-19
- **Status:** Historical; superseded by the 2026-07-29 follow-up
- **Reviewed base:** `origin/main` at `5a316f878490bbca0677555d4de274e6448a077e`
- **Review branch:** `claude/rstrat-readme-2026-07-19`
- **Historical PR:** #1416 (closed, not merged)

## Executive Summary

All 27 R files in `r_strategies/` were reviewed: `_common.R`, the six original
strategies, and all 20 Wave-1 strategies. The scripts parse, and the focused
Python runner tests pass when they are forced to import this worktree. That is
not enough to accept the backtests as point-in-time correct.

The review found four suite-wide blockers:

1. Historical membership comes from the current set of parquet files, creating
   survivorship and future-membership bias.
2. Several strategies use day-`t` return availability to change day-`t`
   weights, and returns are formed without a canonical session calendar.
3. JSON serialization rounds daily returns to four significant digits; small
   returns can become zero before scoring.
4. Broad exception handling frequently turns model, data, or package failures
   into stale or all-zero series that exit successfully and enter the
   tournament.

Until these are fixed and the affected results are regenerated, existing
Wave-1 PSR/DSR values should not be treated as evidence of strategy quality.
PR #1416 must remain open; this audit does not approve the strategy files for
merge or deployment.

## Scope And Method

Reviewed files:

- Shared behavior: `r_strategies/_common.R`, `r_strategies/CONTRACT.md`,
  `scripts/run_r_strategies.py`, and the Python R-strategy adapter.
- Original suite: `reference_xsec_reversal.R`, `cointegration_basket.R`,
  `kalman_trend.R`, `evt_tail_managed.R`, `garch_vol_target.R`, and
  `var_leadlag.R`.
- Wave-1 regime/decomposition: `hmm_regime_timing.R`,
  `threshold_ar_router.R`, `changepoint_trend_reset.R`,
  `hurst_regime_switch.R`, `wavelet_multiscale_trend.R`,
  `bsts_trend_timing.R`, and `frac_diff_longmemory.R`.
- Wave-1 volatility/allocation: `dcc_garch_corr_timing.R`,
  `stochvol_timing.R`, `har_qlike_vol_managed.R`, and
  `rmt_denoised_minvar.R`.
- Wave-1 pairs/dependence: `tvecm_asym_pairs.R`, `copula_pairs.R`,
  `copula_tail_hrp.R`, and `transfer_entropy_leadlag.R`.
- Wave-1 cross-sectional/stat-arb: `pca_residual_reversal.R`,
  `quantile_reg_tail.R`, `network_centrality_xsec.R`,
  `ou_meanreversion.R`, and `ibs_mean_reversion.R`.

Methods included full static review, package-API checks, synthetic probes for
high-risk calculations, local execution where packages and data were present,
R parse checks, and focused Python tests. Package-heavy strategies were not all
executed end-to-end on the production 455-name cache; those gaps are listed
below.

Severity meanings:

- **Blocker:** invalidates the historical return series or defeats the loud-fail
  scoring contract across a material part of the suite.
- **High:** can reverse a signal, materially misstate exposure/PnL, or accept an
  invalid model fit.
- **Medium:** meaningful correctness, reproducibility, or robustness defect that
  should be fixed before trusting tournament rankings.
- **Low:** bounded edge-case, API-fragility, or performance issue.

## Findings

### RSTRAT-001: Current-file universe creates historical lookahead

**Severity: Blocker.** `_common.R:31-32` enumerates the parquet files present at
the final evaluation date. `_common.R:73-87` then uses those names over their
entire available histories. Every strategy inherits current membership; several
also select names using statistics computed through the final `--as-of` date,
including `cointegration_basket.R:45`, `var_leadlag.R:36`,
`tvecm_asym_pairs.R:59`, `transfer_entropy_leadlag.R:46`, and
`dcc_garch_corr_timing.R:54`.

This omits removed/delisted names and admits later constituents before they were
eligible. Extending `--as-of` can also rewrite earlier portfolio membership.

**Required change:** use effective-dated membership and tradeability known at
`t-1`, including terminal returns for removals. If that history is unavailable,
use a frozen ex-ante universe or a separately maintained investable index and
label the limitation explicitly.

### RSTRAT-002: Realized availability changes same-day weights

**Severity: Blocker.** `reference_xsec_reversal.R:51`,
`pca_residual_reversal.R:140`, `quantile_reg_tail.R:153`, and
`ou_meanreversion.R:122` filter names using the realized day-`t` return before
ranking, demeaning, or normalizing. `ibs_mean_reversion.R:141`,
`copula_pairs.R:181-186`, and `copula_tail_hrp.R:135-139` renormalize over the
legs whose day-`t` returns happen to be present. `network_centrality_xsec.R:158`
uses a different zero-return convention.

The reviewed local panel contained 929 next-session gaps across 25 dates,
including dates missing 286-311 names, so this is not a theoretical edge case.

**Required change:** construct and freeze weights from information available at
`t-1`. Apply a documented stale-price, data-gap, and delisting policy to those
fixed holdings; do not reallocate after observing day-`t` availability.

### RSTRAT-003: Missing sessions are treated as one-day returns

**Severity: Blocker.** Multiple strategies compute returns across adjacent rows
without checking that the rows are adjacent exchange sessions. See
`cointegration_basket.R:59`, `var_leadlag.R:33`, `tvecm_asym_pairs.R:73`,
`copula_pairs.R:142`, `copula_tail_hrp.R:107`, and
`transfer_entropy_leadlag.R:43`. A ticker returning after a missing bar can
therefore contribute a multi-session move as a one-day return alongside peers'
one-session returns.

**Required change:** reindex to one canonical exchange-session calendar before
forming returns. Never calculate a one-day return across a missing prior
session; handle stale marks and terminal events explicitly.

### RSTRAT-004: JSON output loses material precision

**Severity: Blocker.** `_common.R:61` calls `jsonlite::toJSON()` with the default
`digits = 4`. A reproduced example serialized `0.00004999` as `0`; with
`digits = NA` it remained `4.999e-05`. This alters mean, variance, skew, PSR, and
DSR before Python sees the data.

**Required change:** serialize with `digits = NA` and add a round-trip test using
small positive and negative returns.

### RSTRAT-005: Model and data failures masquerade as valid output

**Severity: Blocker.** Broad `tryCatch(..., NULL/NA)` blocks suppress unexpected
I/O, schema, package-API, and programming errors throughout the suite. Examples
include `hmm_regime_timing.R:82`, `threshold_ar_router.R:78`,
`wavelet_multiscale_trend.R:58`, `pca_residual_reversal.R:79`,
`quantile_reg_tail.R:105`, and `transfer_entropy_leadlag.R:72`.

EVT, GARCH, DCC, stochastic-volatility, HAR, RMT, and other rolling-fit scripts
can retain stale state after a failed refresh. In a synthetic probe, EVT and
GARCH each emitted 528 zero returns, exited 0, and produced a scoreable round
despite never completing a valid fit.

**Required change:** catch only enumerated numerical degeneracies. Infrastructure,
schema, and API errors must exit nonzero. Track successful fit count and model
age; fail or move explicitly to cash when a scheduled refresh fails, and never
score a run in which no model fit succeeded.

### RSTRAT-006: Invocation and output validation fail open

**Severity: High.** `_common.R:24` returns `NULL` for a missing or duplicated
`--as-of`; `_common.R:43` then skips the PIT cutoff. `_common.R:32` treats a
missing/unreadable data directory as an empty valid universe. `_common.R:53`
silently deletes non-finite returns, potentially hiding a numerical failure or
extreme loss.

**Required change:** require each invocation argument exactly once, parse and
validate the cutoff, validate the input directory and minimum schema/coverage,
and make the writer reject unequal lengths, non-finite values, duplicate dates,
or non-ascending dates. Callers should remove intentional warm-up rows before
writing.

### RSTRAT-007: Strategies do not emit comparable daily samples

**Severity: High.** Cointegration, VAR, TVECM, and transfer entropy omit
no-position or failed-fit dates. Copula pairs includes 252 warm-up days as
zeros. Cointegration and TVECM drop the final incomplete 1-20-session trade
block (`cointegration_basket.R:65`, `tvecm_asym_pairs.R:98`). These choices alter
sample size, volatility, and PSR in strategy-specific ways.

**Required change:** define one suite-wide sample contract: one row per canonical
session after each strategy's explicit warm-up, zero only for a genuine cash
position, and no row for pre-live warm-up. Fit failure remains an error, not a
cash day. Process the final partial holding block through `--as-of`.

### RSTRAT-008: Seven forecast signals are applied one session late

**Severity: High.** EVT, GARCH, DCC, stochastic volatility, changepoint, Hurst,
and fractional-difference loops construct a position from data ending at
`t-1`, then apply it to return `t+1` instead of `t`. Relevant sites include
`evt_tail_managed.R:55-65`, `garch_vol_target.R:45-62`,
`dcc_garch_corr_timing.R:127-137`, `stochvol_timing.R:54-65`,
`changepoint_trend_reset.R:85-91`, `hurst_regime_switch.R:59-71`, and
`frac_diff_longmemory.R:98-108`.

**Required change:** state the information/execution convention in each script,
then pair a close-`t-1` signal with return `t`, or build a close-`t` signal and
pair it with return `t+1`. Add a deterministic index-alignment test.

### RSTRAT-009: EVT exponential-limit VaR formula is wrong

**Severity: High.** `evt_tail_managed.R:46` uses
`log((nn / nu) * (1 / p))`; the `xi -> 0` limit is
`log((nu / nn) / p)`. A representative probe returned `0.08916` instead of
`0.04295`.

**Required change:** correct the ratio, use `expm1()` near zero, and test
continuity around `xi = 0`.

### RSTRAT-010: GARCH conditional volatility is frozen between refits

**Severity: High.** `garch_vol_target.R:45-53` computes a one-step forecast only
inside the 21-session parameter-refit block and reuses it until the next refit.
New shocks do not update conditional state.

**Required change:** parameters may be refit monthly, but filter the conditional
state and generate a fresh one-step volatility forecast each session.

### RSTRAT-011: Wavelet endpoint signal is boundary-contaminated

**Severity: High.** `wavelet_multiscale_trend.R:39` uses a periodic boundary on
non-periodic log-price levels, and line 61 reads the contaminated endpoint. In a
strictly increasing synthetic series, the reconstructed tail slope became
negative. The documented D4 band is also one octave off: it is approximately
`>=16d`, not `>=8d`.

**Required change:** use a causal or past-padded decomposition, or read outside
the boundary cone and lag execution. Correct and test the scale mapping.

### RSTRAT-012: Hurst is estimated and interpreted on the wrong process

**Severity: High.** `hurst_regime_switch.R:52` estimates H on integrated
log-price levels but applies the `H = 0.5` random-walk threshold as if the input
were stationary increments. In a probe of 200 simulated 150-point random walks,
every estimate exceeded `0.55`, collapsing the router toward momentum.

**Required change:** estimate on stationary increments/returns and calibrate
thresholds against the chosen estimator's finite-sample null distribution.

### RSTRAT-013: Fractional-difference forecast is not a return forecast

**Severity: High.** `frac_diff_longmemory.R:79-101` forecasts the centered
fractionally differenced level and treats its sign as next-return direction.
Those signs are not equivalent. The convolution also omits the final known term.

**Required change:** invert the fractional transform to obtain the next expected
log-price and compare it with the current log-price, or model returns directly.
Test the convolution against a package/reference implementation.

### RSTRAT-014: DCC basket formation looks through the backtest

**Severity: High.** `dcc_garch_corr_timing.R:54` ranks tickers by average dollar
volume using their full history through final `--as-of`, then applies that basket
to earlier dates.

**Required change:** reform the basket at each rebalance using data through
`t-1`, or freeze it from a pre-backtest formation window.

### RSTRAT-015: HAR target is not the variance of the traded index

**Severity: High.** `har_qlike_vol_managed.R:57-66` averages constituent
Garman-Klass variances, omits cross-covariances and overnight variance, then
trades close-to-close index returns. Lines 113-121 can silently replace the
defining OHLC estimator with squared returns after broad read/schema failures.
The optimizer also ignores its convergence code.

**Required change:** use actual index/ETF OHLC with an overnight-aware estimator,
or construct a covariance-aware aggregate; enforce OHLC coverage and optimizer
convergence, and do not silently substitute a different strategy.

### RSTRAT-016: RMT target weights are effectively reset every day

**Severity: High.** `rmt_denoised_minvar.R:115` applies unchanged target weights
to every daily return between monthly optimization dates. A real held portfolio's
weights drift after each asset return.

**Required change:** track holdings/NAV and drift end-of-day weights, resetting
only on rebalance dates. Define the missing-return policy for every held asset.

### RSTRAT-017: TVECM regime-speed calculation uses the wrong coefficient

**Severity: High.** `tvecm_asym_pairs.R:139-143` treats
`phi = a1 - beta * a2`, the coefficient in delta-spread, as the spread level AR
coefficient. The level coefficient is `rho = 1 + phi`; choosing the most
negative `phi` as fastest can select oscillatory or unstable dynamics.

**Required change:** validate stable companion roots and rank regimes by
`abs(rho)` or half-life, including short-run lag coefficients.

### RSTRAT-018: Transfer entropy includes the source in its target index

**Severity: High.** `transfer_entropy_leadlag.R:68` tests each source ticker
against an index containing that same ticker, creating mechanical information
flow in both directions. Its rolling workload also performs about 2,000 shuffled
TE estimates every five sessions in serial and may exceed the 900-second limit.

**Required change:** build a leave-one-out index for each source. Cache
discretized windows and parallelize or reduce the pre-registered workload after
measuring power/runtime on the production host.

### RSTRAT-019: Quantile signal measures width, not tail asymmetry

**Severity: High.** `quantile_reg_tail.R:152` uses `q90 - q10`, which is a
conditional interval width. It buys predicted dispersion and shorts low
dispersion; quantile crossing can create artificial negative values. Lines
140-152 can also combine one newly fitted quantile leg with one stale leg.

**Required change:** fit `q50`, use `(q90 - q50) - (q50 - q10)`, enforce
noncrossing quantiles, replace all legs atomically, and impose a maximum model
age.

### RSTRAT-020: PCA residual book is not factor neutral

**Severity: High.** `pca_residual_reversal.R:142` only dollar-neutralizes raw
stock weights, leaving market and retained-PC exposure. Line 108 zero-fills
missing factor returns, contaminating residuals for otherwise complete names.

**Required change:** project holdings against estimated factor loadings or add a
daily beta hedge before gross normalization. Build factors from a valid
contemporaneous subset rather than treating missing returns as exact zero.

### RSTRAT-021: Mean subtraction reverses intended signal signs

**Severity: High.** Mean subtraction in `pca_residual_reversal.R:142`,
`network_centrality_xsec.R:147`, and `ou_meanreversion.R:125` can turn weak longs
into shorts and weak shorts into longs. A local OU run flipped 20,176 of 151,552
active signals (13.3%). `ibs_mean_reversion.R:141` is separately almost always a
fully invested long book; it can allocate 100% to one name and had about 0.56
market beta in the local run.

**Required change:** require both sides and normalize positive and negative
sleeves separately to `+0.5/-0.5`, or use a sign-constrained factor-neutral
optimizer. Add per-name/gross caps and classify or hedge IBS as directional.

### RSTRAT-022: Bayesian/state-space fits lack reproducibility and quality gates

**Severity: Medium.** `bsts_trend_timing.R:50` does not seed posterior prediction
and uses few post-burn draws without ESS/convergence checks; line 56 can assign
the sign of the mean while sizing from a contradictory `P(up)`. Stochastic
volatility uses one unseeded chain, no diagnostics, and the last in-sample latent
state rather than the predictive API (`stochvol_timing.R:46-54`). HMM applies the
filtered current-state probability without propagating through the transition
matrix and accepts exhausted Baum-Welch fits (`hmm_regime_timing.R:69-83`).
Kalman does not check optimizer convergence (`kalman_trend.R:38-42`).

**Required change:** deterministic evaluation-date seeds, predictive rather than
filtered quantities, predeclared ESS/convergence gates, coherent direction and
size, and nonzero failure for invalid fits.

### RSTRAT-023: Pair selection and exposure claims are under-specified

**Severity: Medium.** Cointegration and TVECM perform many in-sample pair tests
without adequate multiplicity/holdout control and permit repeated names.
`copula_pairs.R:35` calls return correlation a stationary relation without
estimating a hedge ratio or testing the spread; lines 183-186 produce two units
of leg gross while documenting one. `copula_tail_hrp.R:36-63` chooses the first
alphabetical complete names and can allocate 100% to a near-flat series.
`var_leadlag.R:56` uses unrestricted own lags, so its forecast is not isolated
cross-asset lead-lag alpha.

**Required change:** add PIT formation/validation splits, appropriate
stationarity/rank tests and multiplicity control, disjoint-name/exposure limits,
correct gross normalization, liquidity/staleness selection, weight caps, and an
incremental VAR forecast versus each asset's univariate baseline.

### RSTRAT-024: Network fallback changes the strategy silently

**Severity: Medium.** `network_centrality_xsec.R:28` silently substitutes a
marginal-correlation network when `glasso` is unavailable. Line 81 asks igraph
for nonexistent `E(g)$weights` and passes deprecated `scale = TRUE`; it works
only because `NULL` currently causes inference of the singular `weight`
attribute.

**Required change:** require `glasso` or version and score the fallback as a
separate strategy. Use `E(g)$weight`, remove the deprecated argument, and add a
pinned-package smoke test.

### RSTRAT-025: Remaining bounded defects

**Severity: Low.** `reference_xsec_reversal.R:48` evaluates `2:1` on a panel
with exactly one return date and indexes a nonexistent row. Kalman omits its
first valid out-of-sample return (`kalman_trend.R:62`). Stochastic volatility
keeps all latent states while consuming only the last one. HAR reads every
parquet twice, and `_common.R:41` generally decodes unused columns.

**Required change:** add the small-panel guard, correct the Kalman start index,
use `keeptime = "last"`, and reduce duplicate/unneeded parquet reads after the
correctness work.

### RSTRAT-026: Contract documentation overstates validation

**Severity: High documentation defect.** `CONTRACT.md:60-67` versions stale
in-sample scores and says all Wave-1 strategies are PIT-verified. This audit
demonstrates that the claim is false. The rule at line 43 also says the helper
drops non-finite output even though silently deleting those rows can hide a
failed strategy.

**Required change:** remove runtime score snapshots from versioned contract
documentation, mark PIT correctness as pending this audit, and change the writer
contract from silent filtering to explicit validation.

## File Coverage Map

| File | Principal finding IDs |
|------|-----------------------|
| `_common.R` | 001-006 |
| `reference_xsec_reversal.R` | 001-003, 025 |
| `cointegration_basket.R` | 001, 003, 005, 007, 023 |
| `kalman_trend.R` | 005, 022, 025 |
| `evt_tail_managed.R` | 005, 008, 009 |
| `garch_vol_target.R` | 005, 008, 010 |
| `var_leadlag.R` | 001, 003, 005, 007, 023 |
| `hmm_regime_timing.R` | 001, 005, 022 |
| `threshold_ar_router.R` | 001, 005 |
| `tvecm_asym_pairs.R` | 001, 003, 005, 007, 017, 023 |
| `dcc_garch_corr_timing.R` | 001, 005, 008, 014 |
| `wavelet_multiscale_trend.R` | 001, 005, 011 |
| `bsts_trend_timing.R` | 001, 005, 022 |
| `stochvol_timing.R` | 001, 005, 008, 022, 025 |
| `har_qlike_vol_managed.R` | 001, 005, 015, 025 |
| `hurst_regime_switch.R` | 001, 005, 008, 012 |
| `changepoint_trend_reset.R` | 001, 005, 008 |
| `frac_diff_longmemory.R` | 001, 005, 008, 013 |
| `copula_pairs.R` | 001, 003, 005, 007, 023 |
| `copula_tail_hrp.R` | 001, 003, 005, 023 |
| `rmt_denoised_minvar.R` | 001, 005, 016 |
| `pca_residual_reversal.R` | 001-003, 005, 020-021 |
| `transfer_entropy_leadlag.R` | 001, 003, 005, 007, 018 |
| `quantile_reg_tail.R` | 001-002, 005, 019 |
| `network_centrality_xsec.R` | 001-002, 005, 021, 024 |
| `ou_meanreversion.R` | 001-002, 005, 021 |
| `ibs_mean_reversion.R` | 001-002, 005, 021 |

## Verification Evidence

- All 27 `*.R` files parsed under R with
  `RENV_CONFIG_AUTOLOADER_ENABLED=FALSE`.
- The serializer precision loss, missing-directory success, stale/all-zero
  EVT/GARCH behavior, wavelet endpoint reversal, Hurst null behavior, and
  day-`t` availability/sign-flip counts were reproduced with local or synthetic
  probes.
- Focused Python tests passed: `10 passed` for
  `tests/unit/research/test_r_strategy_runner.py` and
  `tests/unit/scripts/test_run_r_strategies.py`.
- The first `uv run pytest` attempt inherited the stale main checkout's active
  `.venv` and produced a false `StrategyTournament.save_leaderboard` failure.
  Re-running with this worktree's `src` explicitly on `PYTHONPATH` passed. This
  was an environment/import-isolation issue, not a source failure.
- The local R library lacked some specialist packages, including `rmgarch`,
  `stochvol`, `nlshrink`, and `RMTstat`; those strategies received static/API
  review but not complete local fits.
- The production 455-name gmk panel and timer were not rerun as part of this
  review. Existing return files and tournament rounds remain uncorrected.

## Changes Made In This Review Branch

1. `r_strategies/README.md` was synchronized with all 26 strategy entrants,
   including specialist dependencies for all 20 Wave-1 files.
2. Stale six-strategy runtime/leaderboard claims were removed from the README
   and replaced with durable operational guidance.
3. This audit records the complete review and merge blockers for handoff to the
   next agent and operator.
4. No `*.R` implementation has been modified yet. No historical returns or
   tournament rounds have been regenerated.
5. PR #1416 remains open and unmerged.

The README synchronization is commit `cba761b9`, authored and committed solely
as `raold <oldham@hey.com>` with no co-author trailer. Wave-1 itself is already
present on `origin/main` in commit `5a316f8` (PR #1411), so unchanged Wave-1
files cannot appear as additions in PR #1416. Correctness fixes to those files
will appear normally when implemented. Rewriting `main` merely to alter the
historical metadata of PR #1411 is outside this review and must not be done
implicitly.

## Required Remediation Order

1. Fix `_common.R` argument/input/output validation and full-precision JSON;
   add direct R/helper tests.
2. Define the effective-dated universe, canonical exchange calendar, stale
   mark, delisting, and daily sample contracts before changing individual
   strategies.
3. Apply fixed `t-1` holdings and alignment tests across every strategy.
4. Replace broad failure suppression with typed numerical handling, fit-health
   accounting, and stale-state limits.
5. Fix strategy-specific mathematical defects RSTRAT-009 through RSTRAT-024.
6. Run package-complete synthetic tests locally, then a full gmk backtest from a
   clean state with `--skip-promote`.
7. Invalidate and regenerate prior Wave-1 returns/rounds before considering any
   leaderboard or promotion result.
8. Update this audit with fix commit IDs and verification output, then request a
   second review before merging PR #1416.
