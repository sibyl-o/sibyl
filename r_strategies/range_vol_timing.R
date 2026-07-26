#!/usr/bin/env Rscript
# Strategy: range-vol-managed momentum (base R; T4's range-vol helpers).
# FIRST sleeve on the wave-2 Phase-1 scaffold -- the template T6-T17 copy.
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Signal:
#   market_vol_ann[t] = MEDIAN, across the equity universe, of each name's
#     rolling-21-bar annualized Yang-Zhang vol computed over the window
#     ending t-1 (per-name rstrat_load_ohlcv + rstrat_yz_var, annualized
#     x sqrt(252)). A name with no bar on exactly date t-1, or whose window's
#     YZ variance is non-finite -- including a corrupt-bar negative YZ
#     variance (rstrat_yz_var's own bar-sanity convention: never silently
#     sqrt() a negative), is DROPPED from that date's median, never zeroed.
#   momentum[t] = sign of the equal-weight universe index's cumulative
#     return over (t-64, t-1] (rstrat_market_index) -- a SIGNAL input only,
#     never the return source (rstrat_scaled_ew_book's own header: the
#     index's per-date coverage floor can select a different constituent set
#     than this script's own panel, breaking Sigma w*r == return).
#   w[t] = clamp(0.10 / market_vol_ann[t], 0, 1) * 1{momentum[t] > 0}
# targeting ~10% annualized vol contribution when momentum is positive, flat
# (w = 0) otherwise. A non-finite market_vol_ann[t] (no cross-sectional
# coverage at t-1, or every surviving name's window invalid) forces w[t] = 0
# -- never a partial/fallback estimate.
#
# Book + returns: rstrat_scaled_ew_book (T4) over THIS script's own
# rstrat_panel is the sole source -- never reconciled against
# rstrat_market_index directly (see above). weights_list/returns come from
# the SAME w[] vector in the SAME pass -- no reconstructed second path.
#
# Deterministic -- no stochastic step anywhere in this signal, so no
# rstrat_seed() call.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

YZ_WINDOW       <- 21L    # rolling Yang-Zhang window, bars, ending t-1
MOM_LOOKBACK    <- 64L    # index momentum lookback, bars, over (t-64, t-1]
TARGET_VOL_ANN  <- 0.10   # annualized vol target
MIN_PANEL_DATES <- 90L    # thin-data floor (panel finding: sleeve's own panel)

# The sleeve's OWN panel -- the sole book/return source (T4 book helper).
# Never reconciled against rstrat_market_index (see header).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel) || length(panel$dates) < MIN_PANEL_DATES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Market-vol signal: per-name rolling-YZ_WINDOW-bar annualized YZ vol,
# cross-name median AT each exact date (a name absent from an exact date, or
# whose YZ window is non-finite that date, is dropped from the median --
# never zeroed or carried forward). ---
vol_frames <- list()
for (tk in rstrat_universe(opts$data_dir)) {
  ohlcv <- rstrat_load_ohlcv(opts$data_dir, tk, opts$as_of)
  if (is.null(ohlcv) || nrow(ohlcv) < YZ_WINDOW + 1L) next
  c_prev <- c(NA_real_, head(ohlcv$close, -1L))
  yz <- rstrat_yz_var(ohlcv$open, ohlcv$high, ohlcv$low, ohlcv$close, c_prev,
                      n = YZ_WINDOW)
  vol_ann <- suppressWarnings(sqrt(yz) * sqrt(252))
  # A negative YZ window (corrupt bar) sqrt()s to NaN -- treat as non-finite,
  # never silently propagate a NaN "vol" downstream (carry-forward T4 note).
  vol_ann[!is.finite(vol_ann)] <- NA_real_
  vol_frames[[tk]] <- data.frame(date = ohlcv$date, vol = vol_ann)
}
vol_aligned <- if (length(vol_frames) > 0L) rstrat_align(vol_frames, align = "union") else NULL
vol_med <- numeric(0)
if (!is.null(vol_aligned)) {
  vol_med <- apply(vol_aligned$mat, 1L, function(row) {
    ok <- is.finite(row)
    if (!any(ok)) NA_real_ else median(row[ok])
  })
  names(vol_med) <- as.character(vol_aligned$dates)
}

# --- Momentum signal: index cumulative return over (t-64, t-1], via
# rstrat_market_index -- SIGNAL input only, never the return source. ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
mom <- numeric(0)
if (!is.null(idx) && nrow(idx) > MOM_LOOKBACK) {
  j <- (MOM_LOOKBACK + 1L):nrow(idx)
  mom <- idx$price[j] / idx$price[j - MOM_LOOKBACK] - 1
  names(mom) <- as.character(idx$date[j])
}

# --- Exposure w[t], keyed by DECISION date (panel$dates as character), fed
# STRAIGHT into rstrat_scaled_ew_book below -- the same vector this loop
# builds, no second/reconstructed code path. ---
n_dates <- length(panel$dates)
w <- stats::setNames(rep(NA_real_, n_dates), as.character(panel$dates))
for (i in 2:n_dates) {
  tm1 <- as.character(panel$dates[i - 1L])
  v <- if (tm1 %in% names(vol_med)) vol_med[[tm1]] else NA_real_
  if (!is.finite(v)) {
    w[[i]] <- 0   # non-finite market-vol -> flat, never a fallback estimate
    next
  }
  m <- if (tm1 %in% names(mom)) mom[[tm1]] else NA_real_
  mom_on <- is.finite(m) && m > 0
  scale <- min(max(TARGET_VOL_ANN / v, 0), 1)
  w[[i]] <- if (mom_on) scale else 0
}

book <- rstrat_scaled_ew_book(panel, w)
rstrat_write_returns(opts$out, book$dates, book$returns)
if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, book$weights_list)
}
