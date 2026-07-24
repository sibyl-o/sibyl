#!/usr/bin/env Rscript
# Strategy: Campbell-Grossman-Wang high-volume reversal (base R, volume data).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "meanrev" note -- a THIRD entrant in the "meanrev" theme, alongside
# `ou_meanreversion.R` (OU/AR(1) half-life dislocation z-score) and
# `ibs_mean_reversion.R` (Internal Bar Strength intra-bar exhaustion). Unlike
# those two (a parametric equilibrium fit and an intraday-range trigger,
# respectively), THIS sleeve is the textbook Campbell-Grossman-Wang (1993)
# construction: a short-horizon price move accompanied by UNUSUALLY HIGH
# relative trading volume is more likely a liquidity-driven overreaction that
# tends to revert, while the SAME move on unremarkable-or-low relative volume
# is read as information-driven and left to drift/continue. It is also a NEW
# hypothesis vs the retired xsec/trend-theme members amnestied 2026-07-18 (no
# theme-lineage claim here -- meanrev never lost a member).
#
# Contrast with `volume_price_confirm.R` (T15, same wave, also base R,
# close/volume-derived): T15's signal is a CONFIRM/FADE construction --
# momentum kept at full weight when volume confirms (z>0), faded at a fixed
# -0.5x multiplier when it does not -- refit every 5 bars and carried daily.
# THIS sleeve instead multiplies a (t-6, t-1] 5-bar return by the (signed,
# continuous) dollar-volume z-score itself, with a REVERSAL sign flip
# (`-ret_5d * z`) and recomputed fresh EVERY day (no refit cadence, no
# between-day carry) -- a shorter lookback, a continuous rather than
# binary/fixed-fade volume term, and the opposite economic prior (high-volume
# moves are OVERREACTIONS to fade, not confirmations to ride).
#
# Per-name signal, computed at decision position i in the sleeve's own
# aligned return matrix (the `amihud_illiquidity_xsec.R` / `volume_price_confirm.R`
# indexing convention: "i == t-1" in the plan's PIT terms -- `mat[i, ]` is
# the LAST fully realized return, `mat[i+1, ]` is r[t+1]):
#
#   ret_5d_i(name) = cumulative return over (t-6, t-1]
#                   = prod(1 + ret_j : j in window (i-4):i) - 1
#     a RET_WINDOW = 5-bar compounded-return window ending t-1. Validity floor
#     (plan-mandated, verbatim: "ret_5d needs all 5 bars"): since the window
#     IS exactly 5 bars, this floor requires ALL 5 return bars finite -- there
#     is no partial-window compounding path; a name with any non-finite bar in
#     that window is EXCLUDED this rebalance (never zero-fed), matching the
#     T15 momentum-floor convention (RET_WINDOW == MIN_RET_VALID_BARS).
#
#   dollar_vol_j(name) = close_j * volume_j                (same-bar values,
#     sourced from `rstrat_load_ohlcv` -- PIT + bar-sanity -- matched onto
#     the sleeve's own `rstrat_panel(value = "ret")` return matrix's exact
#     [date x ticker] grid via the `build_aligned_matrix` helper, the same
#     join idiom `amihud_illiquidity_xsec.R`/`volume_price_confirm.R`
#     established). Guard: close > 0 and finite (re-checked defensively;
#     already guaranteed by `rstrat_load_ohlcv`'s own bar-sanity filter) AND
#     volume > 0 and finite -- any bar failing the guard contributes NA to
#     `dollar_vol_j`, dropped from both windows below, never fabricated as 0.
#     Dollar-volume validity is NOT additionally gated on that bar's own
#     return being finite -- a halt-guarded return NA does not by itself
#     invalidate an otherwise-sane close/volume print (the two guards are
#     independent, T15's convention unchanged).
#
#   dv_mean_5_i(name) = mean(dollar_vol_j : j in window (i-4):i, finite)
#     the trailing 5-bar mean dollar volume, window ending t-1 -- the SAME
#     window span as the ret_5d window above (not independently floored;
#     see the reference note below).
#
#   dv_mean_63_i(name), dv_sd_63_i(name) =
#     mean / sample sd of dollar_vol_j over window (i-62):i, finite values
#     only -- that SAME name's trailing 63-bar reference window, ending
#     t-1 (plan note: "dollar_vol_z_5d = trailing 5-bar mean dollar volume vs
#     the SAME name's trailing 63-bar mean/sd, both ending t-1" -- resolved
#     here as the T15 same-name, same-window-end nested pair: the 5-bar
#     window is the tail slice of the 63-bar reference window, both anchored
#     at t-1). Validity floor (plan-mandated, verbatim T14/T15 convention): a
#     name needs >= MIN_DV_VALID_BARS = 42 finite dollar-volume bars inside
#     the 63-bar reference window to be included in this rebalance's
#     cross-section at all; below that floor the name is EXCLUDED this
#     rebalance entirely (never reaches the z-score/signal step), and may
#     re-enter the NEXT day if its window then clears the floor. The nested
#     5-bar mean is NOT separately floored (the plan pins exactly two floors:
#     the 42-of-63 dollar-volume floor and the 5-of-5 ret_5d floor) -- it is
#     computed over whatever finite bars the (already-validated) reference
#     window's tail happens to contain, and is itself guarded to be finite
#     (>= 1 finite bar) before the z-score is attempted; a name whose
#     trailing-5 slice is entirely non-finite (despite passing the 63-bar
#     floor via bars earlier in the window) is excluded at the z-score step
#     below, same "exclude, don't fabricate" reasoning as everywhere else in
#     this file.
#
#   z_i(name) = (dv_mean_5_i - dv_mean_63_i) / dv_sd_63_i
#     Guard: dv_sd_63_i finite and > 0 (a degenerate constant-dollar-volume
#     reference window -- e.g. a halted or perfectly flat name -- produces
#     sd == 0, and (dv_mean_5 - dv_mean_63)/0 is NaN whenever the two means
#     are then also identical, or +-Inf otherwise; either way `is.finite(z)`
#     catches it) AND z itself finite; a name failing either check is
#     EXCLUDED this rebalance (never reaches the signal step) rather than
#     folded in with a fabricated z.
#
#   signal_i(name) = -ret_5d_i * z_i
#     the LITERAL Campbell-Grossman-Wang product, per the plan: NOT gated on
#     the sign of z. High-volume moves (z > 0) get the textbook reversal sign
#     flip -- a positive ret_5d with z > 0 produces a NEGATIVE signal (short
#     the high-volume winner, expecting reversion) and vice versa. Low-volume
#     moves (z < 0) flip the sign again, so a positive ret_5d with z < 0
#     produces a POSITIVE signal -- the plan's explicit "low-volume moves
#     drift" case: quiet-volume momentum is read as continuation, not faded.
#     Implemented exactly as `-ret_5d * z`, no confirm/fade branching (unlike
#     `volume_price_confirm.R`'s T15 fixed -0.5x fade multiplier) and no
#     separate sign-of-z gate.
#
# Book: `rstrat_neutralize_weights(signal)` over exactly the surviving
# (ret_5d-floor AND dollar-volume-floor AND finite-z) names -- dollar-neutral,
# gross-normalized to 1. DAILY rebalance (plan-mandated, verbatim: "Book =
# rstrat_neutralize_weights(signal), daily rebalance") -- UNLIKE T14/T15's
# REFIT_EVERY-bar-refit-then-carry cadence, this sleeve recomputes the full
# signal and book EVERY decision day, so there is no carried-weights state to
# thread through the loop: `weights_list[[d_t]]` is always this day's FRESH
# book (or the empty book on a day whose surviving cross-section has fewer
# than 2 names -- `cur_weights <- NULL`, a valid flat day realizing exactly
# 0, not a skipped one). A name missing its own next-day bar realizes 0
# within that day's Sigma w*r sum (reference-sleeve "day-t missing-bar"
# convention, unchanged here).
#
# Determinism -- pure base-R arithmetic (rolling mean/sd, cumulative
# product, z-score, `rstrat_neutralize_weights`), no random draw anywhere in
# this file. No `rstrat_seed()` call (no stochastic step).
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

RET_WINDOW         <- 5L    # cumulative-return window ending t-1, bars: (t-6, t-1]
DV_SHORT_WINDOW    <- 5L    # trailing dollar-volume mean window ending t-1, bars
DV_REF_WINDOW      <- 63L   # trailing dollar-volume reference mean/sd window ending t-1, bars
MIN_RET_VALID_BARS <- 5L    # ret_5d floor: ALL RET_WINDOW bars must be finite
MIN_DV_VALID_BARS  <- 42L   # T14/T15-convention floor: >=42-of-63 finite dollar-volume bars

# The sleeve's OWN panel -- reference-sleeve idiom (union-aligned return
# matrix, PIT + halt-gap guarded via rstrat_load_returns). This is the SOLE
# source of realized returns (Sigma w*r) and of the ret_5d leg.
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

FIRST_I <- max(RET_WINDOW, DV_REF_WINDOW)   # earliest row position with both full windows
if (n <= FIRST_I) {
  # Not enough history to form even one window plus one realization -- no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Match each ticker's own (date, close) / (date, volume) -- sourced from
# rstrat_load_ohlcv (PIT + bar-sanity) -- onto `mat`'s exact [date x ticker]
# grid. Pure date-match join (amihud_illiquidity_xsec.R's helper, copied
# verbatim): `mat`'s own NA pattern (halt-gap-guarded returns) is never
# re-derived here, only intersected with the close/volume guard. ---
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
vol_frames <- list()
for (tk in colnames(mat)) {
  ohlcv <- rstrat_load_ohlcv(opts$data_dir, tk, opts$as_of)
  if (is.null(ohlcv)) next
  close_frames[[tk]] <- data.frame(date = ohlcv$date, value = ohlcv$close)
  vol_frames[[tk]]   <- data.frame(date = ohlcv$date, value = ohlcv$volume)
}
close_mat <- build_aligned_matrix(mat, close_frames)
vol_mat   <- build_aligned_matrix(mat, vol_frames)

# Per-bar dollar volume: close * volume. Guard: close finite & > 0 (bar-
# sanity, re-checked defensively) AND volume finite & > 0 (plan-mandated --
# zero/negative volume is not a tradeable bar). NOT gated on that bar's own
# return being finite (see header note) -- independent guards.
valid_dv_bar <- is.finite(close_mat) & close_mat > 0 & is.finite(vol_mat) & vol_mat > 0
dv_mat <- matrix(NA_real_, n, ncol(mat), dimnames = dimnames(mat))
dv_mat[valid_dv_bar] <- close_mat[valid_dv_bar] * vol_mat[valid_dv_bar]

# --- Recomputed EVERY day (no refit cadence, no carried state -- the plan's
# "daily rebalance" convention). weights_list/port come from the exact same
# `cur_weights` object built in this same iteration -- no reconstructed
# second path. ---
port <- rep(NA_real_, n)
weights_list <- list()

for (i in FIRST_I:(n - 1L)) {
  ret_win      <- mat[(i - RET_WINDOW + 1L):i, , drop = FALSE]
  dv_ref_win   <- dv_mat[(i - DV_REF_WINDOW + 1L):i, , drop = FALSE]
  dv_short_win <- dv_mat[(i - DV_SHORT_WINDOW + 1L):i, , drop = FALSE]

  n_valid_ret <- colSums(is.finite(ret_win))
  n_valid_dv  <- colSums(is.finite(dv_ref_win))
  eligible <- (n_valid_ret >= MIN_RET_VALID_BARS) & (n_valid_dv >= MIN_DV_VALID_BARS)
  names_elig <- names(eligible)[eligible]

  cur_weights <- NULL
  if (length(names_elig) >= 2L) {
    ret_5d <- vapply(names_elig, function(nm) {
      col <- ret_win[, nm]           # all finite by construction (floor == window size)
      prod(1 + col) - 1
    }, numeric(1))

    dv_mean_63 <- vapply(names_elig, function(nm) {
      col <- dv_ref_win[, nm]
      mean(col[is.finite(col)])
    }, numeric(1))
    dv_sd_63 <- vapply(names_elig, function(nm) {
      col <- dv_ref_win[, nm]
      sd(col[is.finite(col)])
    }, numeric(1))
    dv_mean_5 <- vapply(names_elig, function(nm) {
      col <- dv_short_win[, nm]
      fin <- col[is.finite(col)]
      if (length(fin) == 0L) NA_real_ else mean(fin)
    }, numeric(1))

    z <- (dv_mean_5 - dv_mean_63) / dv_sd_63
    z_ok <- is.finite(z) & is.finite(dv_sd_63) & dv_sd_63 > 0 &
      is.finite(ret_5d) & is.finite(dv_mean_5)

    names_final <- names_elig[z_ok]
    if (length(names_final) >= 2L) {
      ret_f <- ret_5d[z_ok]
      z_f <- z[z_ok]
      signal <- -ret_f * z_f   # literal Campbell-Grossman-Wang: -ret_5d * z, no sign gate
      cur_weights <- rstrat_neutralize_weights(signal)
    }
  }

  d_t <- key[i]
  if (is.null(cur_weights)) {
    weights_list[[d_t]] <- stats::setNames(numeric(0), character(0))
    port[i + 1L] <- 0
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
