# R Strategy Suite Follow-up Code Review

- **Date:** 2026-07-29
- **Status:** Merge and promotion evidence blocked pending correctness fixes
- **Reviewed base:** `origin/main` at `0dc39499b93ab470717726a92a9faf238f582b42`
- **Review branch:** `claude/rstrat-audit-refresh-2026-07-29`
- **Prior audit:** [`2026-07-19-r-strategy-suite-review.md`](2026-07-19-r-strategy-suite-review.md)

## Executive Summary

This follow-up reviewed every R file currently present in the suite: 38 files in
`r_strategies/` (`_common.R` plus 37 discoverable entrants) and 3 files in
`r_strategies/retired/`. It also reviewed the Python runner, roster, cost model,
tournament aggregation, promotion pre-filter, and the tests that claim
weights/return reconciliation.

The suite is syntactically healthy and its focused plumbing tests pass. It is
not yet point-in-time correct enough for the historical PSR/DSR leaderboard to
be treated as strategy-quality evidence.

The most serious current findings are:

1. `edm_nonlinear.R` chooses its embedding dimension using a validation target
   from the next, not-yet-known return. This is direct look-ahead.
2. The current-file universe, five-calendar-day gap heuristic, and several
   same-day membership/execution conventions still violate the PIT contract.
3. Broad fit/API failure suppression still produces scoreable zero series or
   indefinitely stale positions throughout Wave-1 and Wave-2.
4. An exit-0 process that does not rewrite its output can silently rescore a
   prior JSONL as if it were fresh.
5. Contract-v2 promotion checks that a weights file has rows, but does not
   validate dates, finiteness, declared book constraints, leverage, non-empty
   exposure, or return reconciliation at runtime.
6. Weekly R rounds are nested full-history backtests. The runner scores each
   one with `n_trials=1`, then the leaderboard treats overlapping weekly PSR
   snapshots as independent observations for another DSR calculation. The
   frozen shuffled null is permutation-invariant under this scorer and therefore
   cannot test whether timing structure was destroyed.

No `*.R` implementation was changed in this review. The documentation changes
on this branch make the unresolved state explicit for the next Claude/operator.
The eventual implementation PR should remain unmerged until the critical,
blocker, and high findings are fixed, the prior artifacts are invalidated, and a
clean package-complete backtest is reviewed again.

## Scope And Method

Reviewed surfaces:

- Shared R behavior: `_common.R`, `CONTRACT.md`, `roster.toml`.
- All 35 active scoring sleeves and both frozen null sleeves.
- All 3 retired sleeves, including confirmation that root-only discovery keeps
  them out of scoring.
- `src/sibyl/research/r_strategy_runner.py`.
- `src/sibyl/research/strategy_tournament.py`.
- `src/sibyl/research/tournament.py`.
- `src/sibyl/research/rstrat_roster.py`.
- `scripts/run_r_strategies.py`, roster sync, and retirement plumbing.
- Focused Python tests and base-R parse checks.

Methods included full static review, package-API checks, deterministic synthetic
probes for high-risk calculations, direct scorer probes, review of test fixture
coverage, and local tests. The Mac worktree has no equities price parquet cache,
so a clean end-to-end run against the production 455-name panel was not possible.

Severity meanings:

- **Critical:** direct look-ahead or another defect that invalidates a strategy's
  claimed out-of-sample series by construction.
- **Blocker:** suite-wide data, timing, or failure semantics that invalidate a
  material share of return series or defeat the loud-fail contract.
- **High:** can materially change signal, exposure, PnL, cost, or promotion
  eligibility.
- **Medium:** meaningful methodology, metadata, reproducibility, or robustness
  defect that must be resolved before interpreting rankings.
- **Low:** bounded edge case or test gap.

## Current Findings

### RSTRAT-027: EDM embedding selection reads the next return

**Severity: Critical.** `edm_nonlinear.R:205` builds the complete as-of series.
At each cycle boundary, `EmbedDimension` is evaluated through `pos_boundary`
(`edm_nonlinear.R:249-250`) with `Tp = 1`, even though `pos_boundary` is the row
whose weight is being selected using data only through the previous row. The
last validation forecast is therefore scored against the not-yet-known return
at the decision date. The selected `E` is then frozen for the full 63-bar cycle.

A direct perturbation of only that future row changed every reported rho and
changed the selected embedding dimension from 8 to 2.

**Required change:** end the embedding-dimension validation target at the final
known return, assert that every library/prediction target is no later than the
decision information cutoff, and add a perturbation test proving that changing
future rows cannot change any earlier selected `E` or weight.

### RSTRAT-028: Wave-2 decision dates do not match the PIT execution contract

**Severity: High; expands RSTRAT-002.** The contract says a book dated `t` uses
information through `t-1`, but several Wave-2 paths use close/return data from
the same date as the emitted weight:

- `dtw_pattern.R:144,228,232` includes row `i` in the query and keys the result
  to `key[i]`.
- `amihud_illiquidity_xsec.R:195,218`, `volume_price_confirm.R:202`,
  `dollar_volume_reversal.R:204`, and `vwap_pressure.R:234` end the signal window
  at the same close used as the book date.
- `ica_residual_xsec.R:206,225` reads the close/return row immediately before the
  realized return and keys the weight to that same row's date.
- `_common.R:360-368` keys a scaled equal-weight book to date `i` but selects
  constituents from returns available on date `i`. This affects
  `range_vol_timing`, `ssa_trend`, `tail_damped_vol_target`, `msgarch_regime`,
  `emd_multiscale`, and `edm_nonlinear`.

With end-of-day inputs, these books include an overnight interval before a
feasible next-open fill, or condition membership on a realization not available
when the contract says the book was formed.

**Required change:** choose one explicit close-to-close or next-open execution
clock, shift book dates/realized intervals consistently, and freeze eligible
holdings before observing the realization row.

### RSTRAT-029: Exit-0/no-write runs can rescore stale output

**Severity: High.** `r_strategy_runner.py:197-237` invokes the script without
removing, truncating, or freshness-stamping the prior return path. If the process
exits 0 without rewriting the file, `_load_returns` reads the previous run and
reports success. The same risk applies to weights. A local probe with a
pre-existing two-row JSONL and an exit-0/no-write process returned
`ok=True, n_returns=2`.

`run_r_strategies.py:423-428` prevents a failed run from counting stale weights,
but it cannot distinguish a successful no-write process because the scorer has
already accepted the stale return artifact.

**Required change:** write every invocation to unique temporary return/weight
paths, require the child to create them, validate them, then atomically replace
the canonical paths only after success. Never score or snapshot a pre-existing
artifact.

### RSTRAT-030: Contract-v2 promotion validates presence, not the book

**Severity: High.** `r_strategy_runner.py:73` accepts parseable weight mappings;
`run_r_strategies.py:243` and `:423-428` reduce promotion evidence to a positive
row count. Runtime code does not enforce:

- ascending, unique, valid decision dates;
- finite numeric weights and known ticker keys;
- the roster's `neutral` or `long_only` constraints;
- gross/net leverage and per-name limits;
- at least one non-flat exposure;
- exact date alignment with returns; or
- `sum(weights[t] * asset_return[t+1]) == emitted_return[t+1]`.

The roster contains no explicit `pit_confidence` overrides, so every row inherits
the default `high` value from `rstrat_roster.py:39`. Promotion trusts that field
even though the runner explicitly labels the universe `survivor`.

**Required change:** validate the full v2 contract before recording promotion
evidence, make PIT confidence explicit per sleeve, and set known survivor-shaped
or unaudited sleeves below the promotion threshold.

### RSTRAT-031: Tournament statistics double-count evidence

**Severity: High.** `score_r_strategy` defaults to `n_trials=1`
(`r_strategy_runner.py:250-260`), and `scripts/run_r_strategies.py:384-399` does
not pass the active or ever-tried count. Every weekly full-history return series
therefore enters the round ledger as an effectively un-deflated PSR.

The leaderboard then computes an IC information ratio over those weekly PSR
values and applies `deflated_sharpe_ratio` again (`tournament.py:627-660`). R
rounds do not set `label_horizon_days`, so the number of valid weekly snapshots
is used as the observation count. Those snapshots are nested backtests sharing
nearly all daily returns, not independent observations.

The daily-return PSR also uses only mean, standard deviation, skew, kurtosis,
and count (`strategy_tournament.py:70-111`). `null_shuffled.R` only reorders the
same return values, so its PSR is exactly identical to the equal-weight source
series. A local probe produced `4.980807874174325e-07` before and after an
arbitrary permutation.

**Required change:** define one statistical layer. Score a fixed, non-overlapping
increment or a single current daily-return history with a pre-registered family
trial count and a serial-correlation-aware Sharpe estimator. Do not use nested
full-history PSRs as independent weekly observations. Redesign the timing null
around a statistic that is sensitive to serial/order structure.

### RSTRAT-032: Wave-2 data failures and missing held returns become cash

**Severity: High; expands RSTRAT-003 and RSTRAT-005.** `_common.R:263-268`
converts OHLCV read failures to `NULL` and absent `volume`/`vwap` to all-NA.
Amihud, volume confirmation, dollar-volume reversal, and VWAP then emit zeros,
empty books, or an empty successful file. This makes a feed/schema failure
indistinguishable from a genuine flat/no-signal result.

After the gap helper deletes a return, Wave-2 books generally fill a missing
realized return with zero, including `amihud_illiquidity_xsec.R:225`,
`ica_residual_xsec.R:226`, and `vwap_pressure.R:266`. A held position still
experiences a halt/reopen or delisting move; zero is not a self-financing mark.

**Required change:** validate required fields and coverage before strategy logic,
fail loudly on cache/schema failure, and implement an explicit stale-mark,
halt/reopen, and terminal-return policy for every held name.

### RSTRAT-033: Missing book rows omit exits, re-entries, and costs

**Severity: High.** `ica_residual_xsec.R:199-201` and
`vwap_pressure.R:238-260` skip unsupported dates instead of emitting an explicit
flattening book. The cost model advances its prior book only across emitted rows
(`r_strategy_runner.py:142-151`). Exits and later re-entries can therefore go
uncharged, and unsupported dates disappear from the scored sample.

**Required change:** emit explicit empty books for real flattening decisions and
keep one canonical post-warm-up session index. If data invalidity means the book
cannot be known, fail the run rather than inventing cash or omitting the date.

### RSTRAT-034: Roster metadata and cost inputs are not trustworthy

**Severity: Medium.** Three long-only implementations are declared
`book="neutral"`: `rmt_denoised_minvar` (`roster.toml:323-328`),
`copula_tail_hrp` (`:350-355`), and `ibs_mean_reversion` (`:378-383`). The roster
validator checks enum membership and a positive timeout, but not non-negative or
bounded `cost_bps`/`assumed_daily_turnover`. A negative turnover value was
accepted in a local probe and turned zero gross return into positive net return.

**Required change:** correct book classifications, validate numeric ranges and
finiteness, and make the cost model reject negative drag inputs.

### RSTRAT-035: Cointegration books treat log-return sums as fractional PnL

**Severity: Medium.** `cointegration_basket.R:67` and
`tvecm_asym_pairs.R:184` form linear combinations of log returns and emit the
result as a fractional portfolio return. The approximation is small for ordinary
moves but distorts large-move and tail PnL, exactly where mean-reversion sleeves
are most exposed.

**Required change:** apply holdings to simple asset returns, or track portfolio
value explicitly and convert the resulting NAV change to a fractional return.

### RSTRAT-036: DTW analog labels overlap the current query

**Severity: Medium.** With `QUERY_LEN=20`, `H=5`, and `e_max=i-5`, the newest
candidate feature window overlaps 15 of 20 query observations and its five-day
label is the final five observations in the current query (`dtw_pattern.R:144-166`).
This is target contamination, even apart from the one-day PIT error in
RSTRAT-028. It defeats the claimed historical-analogue interpretation.

**Required change:** impose a Theiler-style separation. For these constants, a
fully separated candidate label requires `e <= i-25`.

### RSTRAT-037: Range-volatility handling bypasses gap and zero-risk checks

**Severity: Medium.** `range_vol_timing.R:64-65` uses the previous available raw
OHLC row as `c_prev`; `rstrat_load_ohlcv` has no exchange-session gap check. The
Yang-Zhang overnight term can therefore span a halt or missing-session gap. A
finite zero variance reaches `TARGET_VOL_ANN / v` and is capped to full exposure
(`range_vol_timing.R:101-107`).

**Required change:** reindex OHLCV to the canonical session calendar, invalidate
range estimates across gaps, and treat zero/underflowed volatility as invalid or
flat rather than maximum exposure.

### RSTRAT-038: The frozen nulls do not implement their stated controls

**Severity: Medium.** `null_shuffled` preserves the exact return multiset and is
therefore identical to `null_equal_weight` under the current permutation-
invariant PSR. `null_equal_weight` is described as passive, but
`rstrat_market_index` rebuilds equal weights over each day's available names.
Its roster declares zero turnover and zero cost despite daily membership and
weight changes.

**Required change:** define a passive holdings/NAV null with explicit drift and
costs, and use a timing-null test statistic sensitive to ordering or forecast/
realization pairing.

## Historical Finding Reconciliation

The 2026-07-19 IDs remain the durable issue keys. Current disposition:

| ID | Status at reviewed base | Current disposition |
|----|-------------------------|---------------------|
| RSTRAT-001 | **Open / Blocker** | Selection caps are PIT only within the current survivor set. Effective-dated membership, removed names, and terminal returns remain absent. |
| RSTRAT-002 | **Partial / Blocker** | Reference reversal was corrected; copula pairs, HRP, quantile, OU, IBS, six Wave-2 timing books, DTW, ICA, and four volume sleeves still condition timing or membership on same-day data. |
| RSTRAT-003 | **Open / Blocker** | The five-calendar-day heuristic is not an exchange calendar; quantile/IBS bypass it; missing held returns are often zero-filled. |
| RSTRAT-004 | **Partial** | `digits=10` preserves small returns better but still truncates; `digits=NA` and a precision round-trip test remain absent. |
| RSTRAT-005 | **Open / Blocker** | Scoreable all-zero runs, broad catch-all suppression, and unlimited stale state remain across both waves. |
| RSTRAT-006 | **Partial / High** | Required flags improved; data-dir, dates, lengths, ordering, duplicates, and non-finite outputs remain fail-open or silently filtered. |
| RSTRAT-007 | **Partial / High** | Wave-1 and Wave-2 still use different warm-up/sample conventions; cointegration and TVECM drop final partial blocks. |
| RSTRAT-008 | **Open / High** | EVT, GARCH, DCC, stochvol, changepoint, Hurst, and fractional difference remain one session late. |
| RSTRAT-009 | **Open / High** | EVT exponential-limit exceedance ratio remains reversed. |
| RSTRAT-010 | **Open / High** | One-step GARCH, BSTS, stochvol, DCC, and fractional-difference quantities are held across multiweek refit intervals. |
| RSTRAT-011 | **Mitigated by retirement** | Wavelet is excluded from discovery; the endpoint/boundary defect remains in the archived file. |
| RSTRAT-012 | **Open / High** | Hurst is still estimated on integrated levels with uncalibrated thresholds. |
| RSTRAT-013 | **Open / High** | Fractional-difference forecast interpretation and omitted convolution term remain. |
| RSTRAT-014 | **Partial / High** | DCC ranks through `t0`, but full-as-of history eligibility still conditions the basket on future survival. |
| RSTRAT-015 | **Open / High** | HAR target, fallback, overnight omission, and optimizer convergence remain unresolved. |
| RSTRAT-016 | **Open / High** | RMT target weights are reapplied daily rather than drifted between rebalances. |
| RSTRAT-017 | **Open / High** | TVECM still ranks delta-spread `phi` rather than stable level/companion-root dynamics. |
| RSTRAT-018 | **Partial / High** | Refit parallelism improved runtime; transfer entropy still includes the source name in its target index. |
| RSTRAT-019 | **Open / High** | Quantile signal remains interval width, permits crossing, and can mix fresh/stale legs. |
| RSTRAT-020 | **Mitigated by retirement** | PCA is excluded from discovery; factor neutrality and zero-filled factor data remain incorrect in the archived file. |
| RSTRAT-021 | **Open / High** | Network and OU demeaning can reverse intended signs; IBS remains directional/concentrated despite neutral metadata. |
| RSTRAT-022 | **Open / Medium** | Kalman/HMM/BSTS/stochvol fit quality, predictive-state, seed, and convergence gates remain inadequate. |
| RSTRAT-023 | **Open / High** | Pair stationarity/multiplicity/exposure controls remain incomplete; copula gross is doubled; VAR is declared neutral but can have net exposure ±1 and includes own lags. |
| RSTRAT-024 | **Partial / Medium** | `glasso` is now required and edge weights corrected; deprecated API usage and stale/zero-state behavior remain. |
| RSTRAT-025 | **Partial / Low** | Reference small-panel handling is fixed; Kalman's first valid OOS return remains omitted and other bounded items remain. |
| RSTRAT-026 | **Addressed in this docs branch** | README/CONTRACT validation claims and historical runtime snapshots are now marked as non-authoritative and linked to this follow-up. |

## Selected Strategy-Specific Evidence

- **Failure masking:** EVT, HMM, BSTS, stochvol, Hurst, changepoint,
  fractional difference, DCC, network, RMT, HRP, SSA, EMD, tail-damped GARCH,
  MSGARCH, and EDM can preserve zero/stale state after failed scheduled fits.
- **One-session-extra lag:** EVT, GARCH, stochvol, changepoint, Hurst,
  fractional difference, and DCC.
- **Stale one-step forecast:** GARCH, BSTS, stochvol, DCC, and fractional
  difference.
- **Current-day survivor normalization:** copula pairs, HRP, quantile, OU, IBS,
  and the shared scaled-EW helper.
- **Exposure defects:** copula pairs realizes leg gross 2 rather than 1; network
  and OU can reverse sign-gated signals through demeaning; VAR can be fully net
  long or short despite `book="neutral"`; RMT does not drift holdings.
- **Mathematical defects:** EVT limit formula, Hurst process/threshold, fractional
  transform inversion, TVECM speed metric, transfer-entropy self-inclusion,
  quantile-width signal, HAR target, and DTW target overlap.

## File Coverage Map

| File | Principal finding IDs |
|------|-----------------------|
| `_common.R` | 001-006, 028, 032, 037-038 |
| `amihud_illiquidity_xsec.R` | 001, 003, 028, 032 |
| `bsts_trend_timing.R` | 001, 005, 010, 022 |
| `changepoint_trend_reset.R` | 001, 005, 008 |
| `cointegration_basket.R` | 001, 003, 005, 007, 023, 035 |
| `copula_pairs.R` | 001-002, 005, 023 |
| `copula_tail_hrp.R` | 001-002, 005, 023, 034 |
| `dcc_garch_corr_timing.R` | 001, 005, 008, 010, 014, 022 |
| `dollar_volume_reversal.R` | 001, 028, 032 |
| `dtw_pattern.R` | 001, 028, 032, 036 |
| `edm_nonlinear.R` | 001, 005, 027-028, 032 |
| `emd_multiscale.R` | 001, 005, 028, 032 |
| `evt_tail_managed.R` | 001, 005, 008-009 |
| `frac_diff_longmemory.R` | 001, 005, 008, 010, 013 |
| `garch_vol_target.R` | 001, 005, 008, 010, 022 |
| `har_qlike_vol_managed.R` | 001, 005, 015 |
| `hmm_regime_timing.R` | 001, 005, 022 |
| `hurst_regime_switch.R` | 001, 005, 008, 012 |
| `ibs_mean_reversion.R` | 001-003, 021, 034 |
| `ica_residual_xsec.R` | 001, 028, 032-033 |
| `kalman_trend.R` | 001, 005, 022, 025 |
| `msgarch_regime.R` | 001, 005, 028, 032 |
| `network_centrality_xsec.R` | 001, 005, 021, 024 |
| `null_equal_weight.R` | 001, 038 |
| `null_shuffled.R` | 001, 031, 038 |
| `ou_meanreversion.R` | 001-002, 005, 021 |
| `quantile_reg_tail.R` | 001-003, 005, 019 |
| `range_vol_timing.R` | 001, 028, 032, 037 |
| `reference_xsec_reversal.R` | 001, 003, 006, 025 |
| `rmt_denoised_minvar.R` | 001, 005, 016, 034 |
| `ssa_trend.R` | 001, 005, 028, 032 |
| `stochvol_timing.R` | 001, 005, 008, 010, 022, 025 |
| `tail_damped_vol_target.R` | 001, 005, 028, 032 |
| `transfer_entropy_leadlag.R` | 001, 003, 005, 018 |
| `tvecm_asym_pairs.R` | 001, 003, 005, 007, 017, 023, 035 |
| `var_leadlag.R` | 001, 003, 005, 007, 023 |
| `volume_price_confirm.R` | 001, 028, 032 |
| `vwap_pressure.R` | 001, 028, 032-033 |
| `retired/pca_residual_reversal.R` | 020-021 (retired, not discovered) |
| `retired/threshold_ar_router.R` | 005 (retired, not discovered) |
| `retired/wavelet_multiscale_trend.R` | 011 (retired, not discovered) |

## Verification Evidence

- All 41 recursive `*.R` files parsed with
  `RENV_CONFIG_AUTOLOADER_ENABLED=FALSE`: `41 R files parsed`.
- Focused harness, roster, promotion, discovery, retirement, and roster-sync
  tests passed: `69 passed`.
- Weight/return consistency tests passed: `31 passed`. These prove synthetic
  arithmetic reconciliation for covered paths, not PIT correctness, execution
  feasibility, fit health, or runtime promotion validation.
- `scripts/sync_rstrat_roster.py --check` passed; the generated README roster was
  not hand-edited.
- A missing-weekday probe showed the five-calendar-day gap guard accepts a
  Monday-to-Wednesday adjacent-row return.
- EVT's current exponential-limit branch returned `14.753%` where the correct
  limit is `5.668%` for the reviewed probe.
- In 200 simulated random-walk level paths, 200/200 Hurst estimates exceeded
  0.55; even IID returns exceeded 0.55 in 136/200 paths under the current
  estimator/threshold combination.
- Perturbing only EDM's future validation row changed selected `E` from 8 to 2.
- Exit-0/no-write reuse of a pre-existing two-row returns file reproduced
  `ok=True, n_returns=2`.
- The shuffled/null PSR invariance probe produced the exact same value before
  and after permutation: `4.980807874174325e-07`.
- The local worktree contains zero equities price parquet files. Package-complete
  full-panel execution and fresh gmk artifact generation were not performed.

## Changes Made In This Review Branch

1. Added this follow-up audit covering all 41 R files and the current scoring/
   promotion surfaces.
2. Marked the 2026-07-19 audit as a historical record and linked it here.
3. Corrected `r_strategies/README.md` so prior review, PIT, leaderboard, null,
   and promotion claims are not presented as current validation.
4. Corrected `r_strategies/CONTRACT.md` to state the normative fail-loud,
   full-precision, calendar, and book-validation requirements and to mark the
   implementation gaps explicitly.
5. No R implementation, Python implementation, return artifact, tournament
   state, registry state, or production host state was changed.

## Required Remediation Order

1. Freeze rstrat promotion and mark existing leaderboard/round artifacts
   non-authoritative until regeneration.
2. Harden the runner first: unique temporary outputs, freshness checks, strict
   returns/weights schema validation, runtime book/reconciliation checks, and
   bounded roster cost inputs.
3. Define and implement one PIT data contract: effective-dated universe,
   canonical exchange sessions, delisting/terminal returns, stale marks,
   missing-held-return policy, and executable signal/weight timestamps.
4. Fix RSTRAT-027 and all Wave-2 timing/membership issues before any additional
   sleeve breadth work.
5. Fix the original/Wave-1 alignment and mathematical findings 008-024, including
   holdings drift and explicit fit-health/model-age gates.
6. Redesign the statistical layer so daily-return evidence is corrected once for
   multiple testing and serial dependence; do not treat nested weekly histories
   as independent observations.
7. Add adversarial tests for future-row perturbation, missing sessions, stale
   outputs, zero successful fits, stale fit age, non-finite/invalid books,
   flattening turnover, null discrimination, and roster bounds.
8. Invalidate prior rstrat returns/weights/rounds, run a clean package-complete
   `--skip-promote` backtest on gmk, and archive the exact input universe/data
   vintage with the result.
9. Request a second independent review, update this audit with fix commit IDs and
   evidence, then decide whether the implementation PR is mergeable.
