#!/usr/bin/env Rscript
# Strategy: EMD (Empirical Mode Decomposition) multiscale trend extraction (EMD).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# Theme "trend" note (second trend-family entrant, alongside `ssa_trend.R`/T6):
# NEW hypothesis vs BOTH the retired wavelet sleeve (`r_strategies/retired/
# wavelet_multiscale_trend.R`, amnestied 2026-07-18) AND this wave's own
# `ssa_trend.R`/T6. The retired wavelet sleeve used a FIXED-BASIS multiscale
# band-pass filter (wavelet functions chosen a priori). `ssa_trend.R` extracts
# its trend via EIGENTRIPLE RECONSTRUCTION of a trajectory-matrix SVD
# decomposition (data-adaptive singular vectors, but the decomposition itself
# is a single global linear-algebra operation on the embedded matrix). THIS
# sleeve extracts its trend via EMD's ADAPTIVE SIFTING (Huang et al. 1998): an
# iterative, purely LOCAL, nonlinear procedure -- at each sift, the local upper/
# lower envelopes (through cubic-spline interpolation of local extrema) are
# averaged and subtracted, repeatedly, until an IMF's stopping criterion is
# met, then the next IMF is extracted from what remains. No fixed basis
# (wavelet), no global eigendecomposition (SSA) -- the "basis" here is
# literally re-derived from the DATA'S OWN LOCAL EXTREMA at every sifting
# step, making it the most data-adaptive of the three trend-family members.
# Genuinely distinct mechanism, same "trend" theme, not a rebuild of either
# predecessor.
#
# IMF-ordering convention -- VERIFIED EMPIRICALLY on this machine, not assumed
# (plan-mandated -- "confirm whether imf[,nimf] is the lowest-frequency"):
# ran `EMD::emd()`'s own `?emd` help-page example series (`sin(pi*tt2) +
# sin(2*pi*tt2) + sin(6*pi*tt2) + 0.5*tt2`, ndata=3000, `boundary="wave"`,
# i.e. a signal with THREE known frequencies plus a monotonic drift) and
# counted zero-crossings per extracted IMF as a frequency proxy:
#   IMF 1: 55 zero-crossings (matches the sin(6*pi*tt2) HIGH-frequency term)
#   IMF 2: 18 zero-crossings (matches the sin(2*pi*tt2) MID-frequency term)
#   IMF 3:  8 zero-crossings (matches the sin(pi*tt2)   LOW-frequency term)
#   residue: cor(residue, 0.5*tt2) = 0.9995 (the monotonic drift)
# i.e. `imf[,1]` is HIGHEST frequency and frequency DECREASES with column
# index, confirming `imf[,nimf]` (the LAST column) is the LOWEST-frequency
# IMF -- the standard EMD convention (successive sifting peels off
# progressively lower-frequency oscillations, residue last). Cross-checked
# directly against the plan's "residue + last IMF" prescription: reconstructing
# `residue + imf[,nimf]` correlates 0.9961 with the true low-frequency-plus-
# drift signal (`0.5*tt2 + sin(pi*tt2)`), vs only 0.7700 for `residue +
# imf[,1]` -- confirming `residue + imf[,nimf]` (NOT `imf[,1]`) is the correct
# "smooth trend" reconstruction this sleeve implements below.
#
# `boundary="wave"` look-ahead check -- VERIFIED, not assumed (plan-mandated):
# read `EMD:::extractimf`'s source (the internal sifting routine `emd()`
# calls once per IMF). Its boundary-handling block operates ENTIRELY on
# `residue`/`input`, a vector of length `ndata <- length(residue)` -- the SAME
# vector this sleeve passes in as `xt` (a fixed window `idx_logp[(pos-window+1)
# :pos]`, i.e. already capped at t-1) -- indexing only `1:ndata` throughout (its
# wave-reflection extension mirrors the window's OWN boundary extrema back into
# a padded internal buffer, `2*ndata`/`3*ndata` sized, built purely from
# `input`'s own values). There is no `tt`/`xt` argument or code path that reads
# past the vector's own length -- `boundary="wave"` cannot access rows beyond
# what is already inside the window. It is therefore an ENDPOINT-ESTIMATION
# artifact (how the sifting envelope is extrapolated at the window's two
# edges), not a look-ahead risk: this sleeve's window is built PIT-safe
# (`idx_logp[... : pos]` with `pos` capped at the last index-history position
# `<= t-1`) before `emd()` ever sees it, and `boundary="wave"` cannot then
# reach past that cap.
#
# Determinism -- VERIFIED empirically on this machine (EMD sifting has no RNG
# draw: envelope construction is deterministic spline interpolation through
# the signal's own extrema, and the stopping rule is a deterministic tolerance
# comparison): ran `emd(x, boundary="wave")` TWICE on the identical 504-length
# vector and diffed both outputs -- `identical(r1$imf, r2$imf)` and
# `identical(r1$residue, r2$residue)` both TRUE (see the T9 report for the
# executed trace). No `rstrat_seed()` call (no stochastic step).
#
# Signal:
#   Index log-price series built the same way as `ssa_trend.R`/T6:
#   log_price[t] = cumsum(log1p(ret))[t] from `rstrat_market_index`'s
#   per-date `ret` column (SIGNAL only -- see `rstrat_scaled_ew_book`'s own
#   header for why the index is never the return source).
#
#   Rolling window, refit every REFIT_EVERY = 21 bars, KEYED ON DECISION DATE
#   (the sleeve's own panel date sequence), exposure carried STALE between
#   refits -- no daily re-decomposition:
#     - at each refit's decision date t, "t-1" is the immediately preceding
#       panel decision date; avail = count of index log-price points with
#       index date <= that t-1 (PIT: never look past t-1).
#     - PRODUCTION sizing: avail >= EMD_WINDOW_FULL (504) -> window = 504
#       (the spec's literal `(t-504, t-1]` window).
#     - SMALL-PANEL FALLBACK (T5/T6 thin-data convention): when avail < 504,
#       window = max(126, avail - 1); below that floor (avail < 126), this
#       refit is INSUFFICIENT DATA -- skip it, carrying the previous refit's
#       exposure forward (or the initial flat 0 if no refit has yet
#       succeeded) -- same never-a-partial-fallback convention as every
#       other refit-based sleeve in this wave (T6/T7/T8).
#     - `EMD::emd(xt = <window>, boundary = "wave")` -> trend = `residue +
#       imf[, nimf]` (the LAST/lowest-frequency IMF -- see the verification
#       above). DEGENERATE CASE (also verified empirically, not merely
#       asserted): a window with too few local extrema for even one sift to
#       complete (e.g. a near-monotonic drift) returns `nimf == 0` and
#       `imf == NULL`, with `residue` set to the window itself (`identical
#       (residue, xt)` verified TRUE in this case) -- there is no IMF column
#       to add, so trend = residue (the raw window) exactly, which correctly
#       and deterministically yields log_price == trend at the window's last
#       point (a real "not strictly greater" flat result, not a fit failure).
#       This sleeve handles it explicitly (`last_imf <- if (nimf >= 1) imf[,
#       nimf] else 0`) rather than routing it through the non-convergence
#       branch.
#     - exposure = 1 (long) when log_price[last] > trend[last] at the
#       window's last point, else 0 (flat) -- a real result either way, not
#       a carry-forward signal.
#     - An `emd()` ERROR (`tryCatch`), or a non-finite trend/log-price value
#       at the window's last point, is NON-CONVERGENCE for that refit: carry
#       the previous exposure forward (never a partial/hand-rolled fallback),
#       same convention as every other refit-based sleeve in this wave.
#
# Book + returns: rstrat_scaled_ew_book (T4) over THIS script's own
# rstrat_panel is the sole source -- never reconciled against
# rstrat_market_index directly (see above). weights_list/returns come from
# the SAME w[] vector in the SAME pass -- no reconstructed second path. w in
# {0, 1} throughout (per plan).
suppressMessages(library(EMD))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

EMD_WINDOW_FULL  <- 504L   # production EMD window, bars, ending t-1 -- (t-504, t-1]
EMD_WINDOW_FLOOR <- 126L   # small-panel fallback floor -- below this, skip refit
REFIT_EVERY      <- 21L    # refit cadence, bars, keyed on decision date

# MIN_PANEL_DATES: a basic sanity floor on the sleeve's OWN return panel (the
# rstrat_scaled_ew_book book/return source), NOT the EMD fit's own
# 504-bar/126-bar-floor window requirement -- that is handled entirely inside
# emd_trend_signal()'s own small-panel fallback (below EMD_WINDOW_FLOOR a
# refit is simply skipped and the previous exposure carried forward, same
# convention as ssa_trend.R/tail_damped_vol_target.R/msgarch_regime.R). This
# constant only guards against a truly degenerate panel -- a handful of
# dates, not even enough to start the refit loop.
MIN_PANEL_DATES <- 30L

# The sleeve's OWN panel -- the sole book/return source (T4 book helper).
# Never reconciled against rstrat_market_index (see header).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel) || length(panel$dates) < MIN_PANEL_DATES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Index log-price series (SIGNAL only -- never the return source; see
# rstrat_scaled_ew_book's own header). Same construction as ssa_trend.R/T6:
# log_price[t] = cumsum(log1p(ret))[t]. ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
idx_logp  <- cumsum(log1p(idx$ret))
idx_dates <- idx$date

# One refit's EMD trend-vs-price signal. `pos` is the last index-history
# position with idx_dates[pos] <= t-1 (PIT-safe: never reads past pos).
# Returns 1 (long), 0 (flat), or NA_real_ (insufficient data / fit error --
# caller carries the previous exposure forward on NA, never a partial
# fallback).
emd_trend_signal <- function(idx_logp, pos) {
  avail <- pos
  if (avail < EMD_WINDOW_FLOOR) return(NA_real_)
  window_eff <- if (avail >= EMD_WINDOW_FULL) {
    EMD_WINDOW_FULL
  } else {
    max(EMD_WINDOW_FLOOR, avail - 1L)   # small-panel fallback (thin-data convention)
  }
  x <- idx_logp[(pos - window_eff + 1L):pos]
  fit <- tryCatch(EMD::emd(x, boundary = "wave"), error = function(e) NULL)
  if (is.null(fit)) return(NA_real_)
  # Degenerate case (verified empirically, see header): too few extrema for
  # even one sift -> nimf == 0, imf == NULL, residue == x exactly. No IMF
  # column to add; trend = residue (the raw window) exactly.
  last_imf <- if (isTRUE(fit$nimf >= 1L)) fit$imf[, fit$nimf] else rep(0, length(x))
  trend <- fit$residue + last_imf
  n <- length(trend)
  if (n < 1L || length(x) < 1L) return(NA_real_)
  trend_last <- trend[n]
  price_last <- x[length(x)]
  if (!is.finite(trend_last) || !is.finite(price_last)) return(NA_real_)
  if (price_last > trend_last) 1 else 0
}

# --- Exposure w[t], keyed by DECISION date (panel$dates as character), fed
# STRAIGHT into rstrat_scaled_ew_book below -- the same vector this loop
# builds, no second/reconstructed code path. Refit every REFIT_EVERY bars;
# between refits the exposure is carried STALE (unchanged). ---
n_dates <- length(panel$dates)
w <- stats::setNames(rep(NA_real_, n_dates), as.character(panel$dates))
last_exposure <- 0   # flat until the first successful refit (never-a-partial-fallback convention)
for (i in 2:n_dates) {
  refit_now <- ((i - 2L) %% REFIT_EVERY) == 0L
  if (refit_now) {
    tm1 <- panel$dates[i - 1L]
    matches <- which(idx_dates <= tm1)
    pos <- if (length(matches) == 0L) NA_integer_ else max(matches)
    sig <- if (!is.na(pos) && pos >= 1L) emd_trend_signal(idx_logp, pos) else NA_real_
    if (is.finite(sig)) last_exposure <- sig
    # else: leave last_exposure unchanged -- carry the previous refit's
    # value (or the initial flat 0 if no refit has succeeded yet)
  }
  w[[i]] <- last_exposure
}

book <- rstrat_scaled_ew_book(panel, w)
rstrat_write_returns(opts$out, book$dates, book$returns)
if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, book$weights_list)
}
