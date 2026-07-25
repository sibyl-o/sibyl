#!/usr/bin/env Rscript
# Strategy: volume-confirmed momentum continuation, faded when unconfirmed
# (base R, volume data).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "xsec" note -- this wave's FOURTH new xsec entrant, alongside
# `ica_residual_xsec.R` (T10, frozen fastICA-basis residual fade),
# `dtw_pattern.R` (T11, per-name DTW pattern-match continuation), and
# `amihud_illiquidity_xsec.R` (T14, illiquidity-premium characteristic sort),
# and a NEW hypothesis vs the retired `pca_residual_reversal.R`
# (`r_strategies/retired/pca_residual_reversal.R`, READ-ONLY reference,
# amnestied 2026-07-18; the xsec theme lost that member and every new xsec
# entrant this wave is a genuinely distinct hypothesis, not a rebuild -- say
# so per sleeve, per the plan's Global Constraints). Unlike the prior three
# (residual-cleaning against a frozen basis, per-name distance-metric pattern
# matching, and a pure liquidity-characteristic sort), THIS sleeve is a
# TECHNICAL-ANALYSIS confirmation construction: the textbook "volume confirms
# price" heuristic -- a price move accompanied by elevated relative trading
# activity is more likely a genuine, continuing trend, while a move on
# unremarkable (or below-average) volume is more likely noise/exhaustion and
# is faded (partially reversed) rather than simply ignored.
#
# Per-name signal, computed at decision position i in the sleeve's own
# aligned return matrix (the `amihud_illiquidity_xsec.R` / `dtw_pattern.R`
# indexing convention: "i == t-1" in the plan's PIT terms -- `mat[i, ]` is
# the LAST fully realized return, `mat[i+1, ]` is r[t+1]):
#
#   momentum_i(name) = cumulative return over (t-22, t-1]
#                     = prod(1 + ret_j : j in window (i-20):i) - 1
#     a MOM_WINDOW = 21-bar compounded-return window ending t-1. Validity
#     floor (plan-mandated, verbatim: "momentum needs >=21 valid return
#     bars"): since the window IS exactly 21 bars, this floor requires ALL
#     21 return bars finite -- there is no partial-window compounding path;
#     a name with any non-finite bar in that window is EXCLUDED this
#     rebalance (never zero-fed), matching the T14 exclusion convention.
#
#   dollar_vol_j(name) = close_j * volume_j                (same-bar values,
#     sourced from `rstrat_load_ohlcv` -- PIT + bar-sanity -- matched onto
#     the sleeve's own `rstrat_panel(value = "ret")` return matrix's exact
#     [date x ticker] grid via the `build_aligned_matrix` helper, the same
#     join idiom `amihud_illiquidity_xsec.R` established). Guard: close > 0
#     and finite (re-checked defensively; already guaranteed by
#     `rstrat_load_ohlcv`'s own bar-sanity filter) AND volume > 0 and finite
#     -- any bar failing the guard contributes NA to `dollar_vol_j`, dropped
#     from both windows below, never fabricated as 0. Dollar-volume
#     validity is NOT additionally gated on that bar's own return being
#     finite -- a halt-guarded return NA does not by itself invalidate an
#     otherwise-sane close/volume print (the two guards are independent).
#
#   dv_mean_21_i(name) = mean(dollar_vol_j : j in window (i-20):i, finite)
#     the trailing 21-bar mean dollar volume, window ending t-1 -- the SAME
#     window span as the momentum window above (not independently floored;
#     see the reference note below).
#
#   dv_mean_63_i(name), dv_sd_63_i(name) =
#     mean / sample sd of dollar_vol_j over window (i-62):i, finite values
#     only -- that SAME name's trailing 63-bar reference window, ending
#     t-1 (plan note: "the z is the trailing 21-bar dollar-volume mean vs
#     that SAME name's trailing 63-bar mean/sd, both windows ending t-1
#     (panel: reference unpinned)" -- resolved here as a same-name,
#     same-window-end nested pair: the 21-bar window is the tail slice of
#     the 63-bar reference window, both anchored at t-1). Validity floor
#     (plan-mandated, verbatim T14 convention): a name needs
#     >= MIN_VALID_BARS = 42 finite dollar-volume bars inside the 63-bar
#     reference window to be included in this rebalance's cross-section at
#     all; below that floor the name is EXCLUDED this refit entirely (never
#     reaches the z-score/signal step), and may re-enter at the NEXT refit
#     if its window then clears the floor. The nested 21-bar mean is NOT
#     separately floored (the plan pins exactly two floors: the 42-of-63
#     dollar-volume floor and the 21-of-21 momentum floor) -- it is computed
#     over whatever finite bars the (already-validated) reference window's
#     tail happens to contain, and is itself guarded to be finite (>= 1
#     finite bar) before the z-score is attempted; a name whose trailing-21
#     slice is entirely non-finite (despite passing the 63-bar floor via
#     bars earlier in the window) is excluded at the z-score step below,
#     same "exclude, don't fabricate" reasoning as everywhere else in this
#     file.
#
#   z_i(name) = (dv_mean_21_i - dv_mean_63_i) / dv_sd_63_i
#     Guard: dv_sd_63_i finite and > 0 (a degenerate constant-dollar-volume
#     reference window -- e.g. a halted or perfectly flat name -- produces
#     sd == 0, and (dv_mean_21 - dv_mean_63)/0 is NaN whenever the two means
#     are then also identical, or +-Inf otherwise; either way `is.finite(z)`
#     catches it) AND z itself finite; a name failing either check is
#     EXCLUDED this refit (never reaches the signal step) rather than
#     folded in with a fabricated confirm/fade call.
#
#   signal_i(name) = momentum_i * (if (z_i > 0) 1 else -0.5)
#     confirmed moves (elevated relative dollar volume, z > 0) keep the full
#     momentum reading; unconfirmed moves (z <= 0, i.e. average-or-below
#     relative dollar volume) are FADED at -0.5x (a partial reversal, not a
#     simple zero-out -- the plan's exact fade multiplier).
#
# Book: `rstrat_neutralize_weights(signal)` over exactly the surviving
# (momentum-floor AND dollar-volume-floor AND finite-z) names this refit --
# dollar-neutral, gross-normalized to 1. Recomputed every REFIT_EVERY = 5
# bars (the `dtw_pattern.R` T11 cadence, not T14's 21-bar monthly cadence --
# this is a faster-moving momentum/volume confirmation signal, not a
# slow-moving liquidity characteristic). BETWEEN refits the exact SAME
# weight vector is CARRIED and re-emitted EVERY day (the T11/T14 daily-
# emission convention: weights.jsonl gets one line per calendar day, not one
# line per REFIT_EVERY-bar refit, so the reconciliation test can check
# Sigma w*r == return on every daily row). A refit whose surviving set has
# fewer than 2 names, or a degenerate (`rstrat_neutralize_weights`-returned-
# NULL) cross-section, produces no book this period (`cur_weights <- NULL`)
# -- an EMPTY book (`weights: {}`) is written for every day until the NEXT
# successful refit and realizes exactly 0, a valid flat period, not a
# skipped one. A name missing its own next-day bar realizes 0 within that
# day's Sigma w*r sum (reference-sleeve "day-t missing-bar" convention,
# unchanged here).
#
# Determinism -- pure base-R arithmetic (rolling mean/sd, cumulative
# product, z-score, `rstrat_neutralize_weights`), no random draw anywhere in
# this file. No `rstrat_seed()` call (no stochastic step).
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

MOM_WINDOW        <- 21L   # cumulative-return window ending t-1, bars: (t-22, t-1]
DV_SHORT_WINDOW    <- 21L   # trailing dollar-volume mean window ending t-1, bars
DV_REF_WINDOW      <- 63L   # trailing dollar-volume reference mean/sd window ending t-1, bars
MIN_MOM_VALID_BARS <- 21L   # momentum floor: ALL MOM_WINDOW bars must be finite
MIN_DV_VALID_BARS  <- 42L   # T14-convention floor: >=42-of-63 finite dollar-volume bars
REFIT_EVERY        <- 5L    # recompute cadence, bars; carried + re-emitted daily between refits

# The sleeve's OWN panel -- reference-sleeve idiom (union-aligned return
# matrix, PIT + halt-gap guarded via rstrat_load_returns). This is the SOLE
# source of realized returns (Sigma w*r) and of the momentum leg.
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

FIRST_I <- max(MOM_WINDOW, DV_REF_WINDOW)   # earliest row position with both full windows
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

# --- Refit every REFIT_EVERY bars; the resulting dollar-neutral book is
# CARRIED and re-emitted EVERY day between refits (T11/T14 daily-emission
# convention). weights_list/port come from the exact same `cur_weights`
# object in the same pass -- no reconstructed second path. ---
cur_weights <- NULL   # carried book; NULL == "no book yet / last refit unsupportable"
port <- rep(NA_real_, n)
weights_list <- list()

for (i in FIRST_I:(n - 1L)) {
  refit_now <- ((i - FIRST_I) %% REFIT_EVERY) == 0L
  if (refit_now) {
    mom_win     <- mat[(i - MOM_WINDOW + 1L):i, , drop = FALSE]
    dv_ref_win  <- dv_mat[(i - DV_REF_WINDOW + 1L):i, , drop = FALSE]
    dv_short_win <- dv_mat[(i - DV_SHORT_WINDOW + 1L):i, , drop = FALSE]

    n_valid_mom <- colSums(is.finite(mom_win))
    n_valid_dv  <- colSums(is.finite(dv_ref_win))
    eligible <- (n_valid_mom >= MIN_MOM_VALID_BARS) & (n_valid_dv >= MIN_DV_VALID_BARS)
    names_elig <- names(eligible)[eligible]

    cur_weights <- NULL
    if (length(names_elig) >= 2L) {
      momentum <- vapply(names_elig, function(nm) {
        col <- mom_win[, nm]           # all finite by construction (floor == window size)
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
      dv_mean_21 <- vapply(names_elig, function(nm) {
        col <- dv_short_win[, nm]
        fin <- col[is.finite(col)]
        if (length(fin) == 0L) NA_real_ else mean(fin)
      }, numeric(1))

      z <- (dv_mean_21 - dv_mean_63) / dv_sd_63
      z_ok <- is.finite(z) & is.finite(dv_sd_63) & dv_sd_63 > 0 &
        is.finite(momentum) & is.finite(dv_mean_21)

      names_final <- names_elig[z_ok]
      if (length(names_final) >= 2L) {
        mom_f <- momentum[z_ok]
        z_f <- z[z_ok]
        signal <- mom_f * ifelse(z_f > 0, 1, -0.5)   # confirm (1x) vs fade (-0.5x)
        cur_weights <- rstrat_neutralize_weights(signal)
      }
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
