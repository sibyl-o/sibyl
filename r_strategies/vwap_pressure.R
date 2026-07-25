#!/usr/bin/env Rscript
# Strategy: VWAP-pressure continuation (base R, vwap data — wave-2 P1 T17,
# companion to this task's `_common.R::rstrat_load_ohlcv` vwap extension: prior
# to T17 the loader silently dropped the `vwap` column even though CONTRACT.md's
# data-layout line already named it; the loader now surfaces it, defaulted to
# NA_real_ when absent from a parquet, mirroring the pre-existing `volume`
# default -- see `_common.R` for the loader-side note).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "xsec" note -- the wave's FIFTH and LAST xsec entrant, alongside
# `ica_residual_xsec.R` (T10, frozen fastICA-basis residual fade), `dtw_pattern.R`
# (T11, per-name DTW pattern-match continuation), `amihud_illiquidity_xsec.R`
# (T14, illiquidity-premium characteristic sort), and `volume_price_confirm.R`
# (T15, momentum confirmed/faded by dollar-volume z). Unlike all four (a
# residual-cleaning fade, a per-name distance-metric forecast, a liquidity
# characteristic sort, and a momentum/volume confirm-or-fade construction,
# respectively), THIS sleeve is a pure MICROSTRUCTURE-PRESSURE construction: it
# reads the intraday volume-weighted-average price itself as a reference level
# and treats a name's close persistently trading ABOVE its own vwap as evidence
# of sustained buying pressure (and below as selling pressure) that tends to
# CONTINUE over the next several bars -- no volume-confirmation gate, no
# distance metric, no factor residual, just the raw close-vs-vwap dislocation.
# It is also a NEW hypothesis vs the retired xsec/trend/regime-theme members
# amnestied 2026-07-18 (no theme-lineage claim -- xsec's amnestied member,
# `pca_residual_reversal.R`, is already the explicit contrast point for
# `ica_residual_xsec.R`/`amihud_illiquidity_xsec.R`/`volume_price_confirm.R`
# above; this sleeve simply adds a fifth, independently-motivated hypothesis to
# the same theme).
#
# Per-name signal, computed at decision position i in the sleeve's own aligned
# return matrix (the `amihud_illiquidity_xsec.R` / `volume_price_confirm.R` /
# `dollar_volume_reversal.R` indexing convention: "i == t-1" in the plan's PIT
# terms -- `mat[i, ]` is the LAST fully realized return, `mat[i+1, ]` is r[t+1]):
#
#   pressure_j(name) = (close_j - vwap_j) / vwap_j     (same-bar values, sourced
#     from `rstrat_load_ohlcv` -- PIT + bar-sanity on OHLC, vwap a finiteness
#     passthrough -- matched onto the sleeve's own `rstrat_panel(value = "ret")`
#     return matrix's exact [date x ticker] grid via the `build_aligned_matrix`
#     helper, the same join idiom `amihud_illiquidity_xsec.R` established).
#     close ABOVE vwap (pressure > 0) reads as buying pressure that bar; close
#     BELOW vwap (pressure < 0) reads as selling pressure.
#     Guard (plan-mandated, "the T13-review lesson"): vwap finite AND > 0 --
#     vwap <= 0 is TREATED AS MISSING, not a valid (degenerate) reference level
#     (the real cache's vwap coverage is unverified; Polygon rows may carry a
#     literal 0.0 vwap, and a pressure ratio computed against it would either
#     divide-by-zero to Inf/NaN or, worse, silently explode a near-zero-but-
#     positive vwap into a fabricated outsized pressure reading). close is
#     independently re-checked finite & > 0 (already guaranteed by
#     `rstrat_load_ohlcv`'s own bar-sanity filter when a row exists at all) --
#     a bar failing EITHER guard contributes NA to `pressure_j`, dropped from
#     every window below, never fabricated as 0/Inf.
#
#   LOUD coverage guard (plan-mandated, per name, per refit): over the trailing
#   COVERAGE_WINDOW = 63 bars ending t-1, a name needs >= MIN_VWAP_VALID_BARS =
#   ceiling(0.8 * 63) = 51 bars with a finite-AND-POSITIVE vwap (the SAME guard
#   as `pressure_j`'s own validity above -- vwap <= 0 counts as missing here
#   too) to be included in this refit's cross-section AT ALL; below that 80%
#   floor the name is EXCLUDED this rebalance entirely (never reaches the
#   pressure-mean/z-score step) and may re-enter at the NEXT refit if its
#   window then clears the floor. This is deliberately a COVERAGE gate on the
#   raw vwap print, independent of and prior to the 5-bar pressure-mean
#   computation below -- a name can have thin-but-nonzero vwap coverage overall
#   and still fail here even if its particular trailing-5-bar slice happens to
#   be fully populated, because a sparse/unreliable vwap feed for that name is
#   the underlying data-quality signal this guard exists to catch, not just the
#   immediate window's arithmetic.
#
#   mean_pressure_5_i(name) = mean(pressure_j : j in window (i-4):i, finite)
#     the trailing PRESSURE_WINDOW = 5-bar mean pressure, window ending t-1 --
#     continuation reads sustained (multi-bar) pressure, not a single print.
#     NOT separately floored (only the 63-bar coverage gate above is pinned;
#     the T14/T15/T16 nested-window convention: the 5-bar slice is computed
#     over whatever finite bars the already-coverage-gated name happens to
#     have there) but itself guarded to be finite (>= 1 finite bar in that
#     5-bar slice) before the z-score step -- a coverage-gate survivor whose
#     OWN trailing-5 slice is entirely non-finite (despite clearing the 63-bar
#     floor via bars earlier in the window) is excluded at this step, same
#     "exclude, don't fabricate" reasoning as everywhere else in this file.
#
#   signal_i(name) = (mean_pressure_5_i(name) - cross_mean) / cross_sd
#     a CROSS-SECTIONAL z-score of the 5-bar mean pressure over exactly the
#     coverage-gated, finite-mean survivors this refit (the `amihud_illiquidity_
#     xsec.R` zscore(log(amihud)) idiom, applied here to raw mean pressure
#     rather than a log-transformed characteristic -- pressure is already a
#     signed, roughly symmetric ratio, so no log transform is needed). LONG
#     the highest-z names (persistent buying pressure, continuation read),
#     SHORT the lowest-z names (persistent selling pressure). Guard: cross_sd
#     finite and > 0 (a degenerate all-identical-pressure cross-section, e.g.
#     every survivor's close == vwap for the whole window) -- see the
#     coverage/survivor guard below for what happens when this guard fails.
#
# LOUD COVERAGE GUARD -> book-level consequence (plan-mandated, VERBATIM
# instruction): "if < 20 names survive on a date, the book is EMPTY that date
# (flat day)". MIN_SURVIVORS = 20 is checked TWICE per refit -- once right
# after the 63-bar coverage gate (before even attempting the 5-bar mean/z-score
# math) and again after the finite-mean-pressure filter (a coverage-gate
# survivor can still drop out at the finite-5-bar-mean step) -- either
# shortfall, or a degenerate (cross_sd <= 0 / non-finite) cross-section, means
# NO computable book this refit.
#
# ABSENT-DAY CONVENTION (plan-mandated, DELIBERATE DEVIATION from the T14/T15/
# T16 "carry an empty {} book, realize exactly 0" idiom): the plan's literal
# words are "the book is empty that date (flat)" -- read here as "this date
# contributes NOTHING", not as "this date contributes an explicit, provable
# zero". Every OTHER wave-2 P1 xsec/timing sleeve that can go degenerate
# (amihud_illiquidity_xsec.R, volume_price_confirm.R, dollar_volume_reversal.R,
# every `rstrat_scaled_ew_book` timing sleeve) still WRITES that day -- an
# empty `weights: {}` object plus a `return: 0.0` row, both present and
# checkable. THIS sleeve instead follows the older `reference_xsec_reversal.R`
# / `ica_residual_xsec.R` idiom: a degenerate refit's carried state (`cur_
# weights <- NULL`) means a day is SKIPPED entirely -- no `weights_list[[d_t]]`
# key is ever set, and `port[i + 1L]` stays `NA_real_` and is dropped by the
# final `is.finite(port)` filter, so NEITHER a weights row NOR a return row is
# ever emitted for that date. This is chosen deliberately because vwap
# coverage in the real cache is UNVERIFIED (Polygon rows may carry 0.0) and
# this sleeve must degrade HONESTLY on a data-quality shortfall -- asserting a
# provable "the book earned exactly 0.0 today" is itself a claim that requires
# the book to have been meaningfully evaluated and found flat; when the
# UNDERLYING DATA cannot even support evaluating 20 names' pressure at all, "no
# opinion, no row" is the more honest signal than a synthesized zero.
#
# Book: `rstrat_neutralize_weights(signal)` over exactly the surviving (63-bar
# coverage-gated AND finite-5-bar-mean AND finite-cross-z) names this refit --
# dollar-neutral, gross-normalized to 1. Recomputed every REFIT_EVERY = 5 bars
# (the `dtw_pattern.R`/`volume_price_confirm.R` cadence, not T14's 21-bar
# monthly cadence -- vwap-pressure is a faster-moving microstructure signal).
# BETWEEN refits the exact SAME weight vector is CARRIED and re-emitted EVERY
# day (the T11/T14/T15 daily-emission convention, UNCHANGED here) -- only a
# refit's OWN failure (see above) produces the absent-day gap, not the
# between-refit carry itself. A name missing its own next-day bar realizes 0
# within that day's Sigma w*r sum (reference-sleeve "day-t missing-bar"
# convention, unchanged here) -- that per-NAME convention is untouched by the
# per-DAY absent-book convention above; they answer different questions (one
# name's missing realization vs. the whole book's non-existence).
#
# Determinism -- pure base-R arithmetic (rolling mean, z-score,
# `rstrat_neutralize_weights`), no random draw anywhere in this file. No
# `rstrat_seed()` call (no stochastic step).
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

COVERAGE_WINDOW      <- 63L    # trailing vwap-coverage window ending t-1, bars
MIN_COVERAGE_FRAC    <- 0.8    # plan-mandated: < 80% finite-and-positive vwap over the window excludes a name
MIN_VWAP_VALID_BARS  <- ceiling(MIN_COVERAGE_FRAC * COVERAGE_WINDOW)  # 51-of-63
PRESSURE_WINDOW      <- 5L     # trailing mean-pressure window ending t-1, bars
MIN_SURVIVORS        <- 20L    # plan-mandated: <20 survivors this refit -> absent (no book) day
REFIT_EVERY          <- 5L     # recompute cadence, bars; carried + re-emitted daily between refits

# The sleeve's OWN panel -- reference-sleeve idiom (union-aligned return
# matrix, PIT + halt-gap guarded via rstrat_load_returns). This is the SOLE
# source of realized returns (Sigma w*r).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat
n <- length(all_dates)
key <- as.character(all_dates)

FIRST_I <- COVERAGE_WINDOW   # earliest row position with a full 63-bar coverage window (i-62):i
if (n <= FIRST_I) {
  # Not enough history to form even one window plus one realization -- no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Match each ticker's own (date, close) / (date, vwap) -- sourced from
# rstrat_load_ohlcv (PIT + bar-sanity on OHLC; vwap a finiteness passthrough,
# T17's loader extension) -- onto `mat`'s exact [date x ticker] grid. Pure
# date-match join (amihud_illiquidity_xsec.R's helper, copied verbatim):
# `mat`'s own NA pattern (halt-gap-guarded returns) is never re-derived here,
# only intersected with the close/vwap guard. ---
build_aligned_matrix <- function(target_mat, values_by_ticker) {
  out <- matrix(NA_real_, nrow(target_mat), ncol(target_mat), dimnames = dimnames(target_mat))
  rn <- rownames(target_mat)
  for (tk in colnames(target_mat)) {
    d <- values_by_ticker[[tk]]
    if (is.null(d)) next
    idx <- match(as.character(d$date), rn)
    ok <- !is.na(idx)
    if (any(ok)) out[idx[ok], tk] <- d$value[ok]
  }
  out
}

close_frames <- list()
vwap_frames <- list()
for (tk in colnames(mat)) {
  ohlcv <- rstrat_load_ohlcv(opts$data_dir, tk, opts$as_of)
  if (is.null(ohlcv)) next
  close_frames[[tk]] <- data.frame(date = ohlcv$date, value = ohlcv$close)
  vwap_frames[[tk]]  <- data.frame(date = ohlcv$date, value = ohlcv$vwap)
}
close_mat <- build_aligned_matrix(mat, close_frames)
vwap_mat  <- build_aligned_matrix(mat, vwap_frames)

# Per-bar validity + pressure: close finite & > 0 (bar-sanity, re-checked
# defensively) AND vwap finite & > 0 (plan-mandated -- vwap <= 0 is TREATED AS
# MISSING, the T13-review lesson: a Polygon zero/negative vwap print must not
# silently divide into a fabricated pressure reading).
valid_vwap_bar <- is.finite(close_mat) & close_mat > 0 & is.finite(vwap_mat) & vwap_mat > 0
pressure_mat <- matrix(NA_real_, n, ncol(mat), dimnames = dimnames(mat))
pressure_mat[valid_vwap_bar] <-
  (close_mat[valid_vwap_bar] - vwap_mat[valid_vwap_bar]) / vwap_mat[valid_vwap_bar]

# --- Refit every REFIT_EVERY bars; the resulting dollar-neutral book is
# CARRIED and re-emitted EVERY day between refits (T11/T14/T15 daily-emission
# convention). weights_list/port come from the exact same `cur_weights` object
# in the same pass -- no reconstructed second path. A refit that cannot
# support a book (see header: coverage gate < MIN_SURVIVORS, thin 5-bar-mean
# survivor set < MIN_SURVIVORS, or a degenerate cross-section) resets
# `cur_weights <- NULL`; every day this stays NULL (refit day or carried) is
# an ABSENT day -- no weights_list entry, no return row (the deliberate T17
# deviation from the T14/T15/T16 empty-book-realizes-0 convention; see
# header). ---
cur_weights <- NULL   # carried book; NULL == "no book yet / last refit unsupportable"
port <- rep(NA_real_, n)
weights_list <- list()

for (i in FIRST_I:(n - 1L)) {
  refit_now <- ((i - FIRST_I) %% REFIT_EVERY) == 0L
  if (refit_now) {
    cov_win <- valid_vwap_bar[(i - COVERAGE_WINDOW + 1L):i, , drop = FALSE]
    n_valid_vwap <- colSums(cov_win)
    names_cov_ok <- names(n_valid_vwap)[n_valid_vwap >= MIN_VWAP_VALID_BARS]

    cur_weights <- NULL
    if (length(names_cov_ok) >= MIN_SURVIVORS) {
      p_win <- pressure_mat[(i - PRESSURE_WINDOW + 1L):i, names_cov_ok, drop = FALSE]
      mean_pressure <- vapply(names_cov_ok, function(nm) {
        col <- p_win[, nm]
        fin <- col[is.finite(col)]
        if (length(fin) == 0L) NA_real_ else mean(fin)
      }, numeric(1))

      names_final <- names_cov_ok[is.finite(mean_pressure)]
      if (length(names_final) >= MIN_SURVIVORS) {
        mp <- mean_pressure[names_final]
        sdv <- sd(mp)
        if (is.finite(sdv) && sdv > 0) {
          z <- (mp - mean(mp)) / sdv
          cur_weights <- rstrat_neutralize_weights(z)
        }
      }
    }
  }

  d_t <- key[i]
  if (is.null(cur_weights)) {
    # ABSENT day (T17 convention, header note): no weights entry, no return
    # row -- NOT the T14/T15/T16 empty-{}-realizes-0 idiom.
    next
  }
  weights_list[[d_t]] <- cur_weights
  nxt <- mat[i + 1L, names(cur_weights)]
  realized <- nxt
  realized[!is.finite(realized)] <- 0   # missing next-day bar: carry flat, realize 0
  port[i + 1L] <- sum(cur_weights * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])

if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, weights_list)
}
