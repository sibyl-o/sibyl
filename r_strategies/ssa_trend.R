#!/usr/bin/env Rscript
# Strategy: SSA (Singular Spectrum Analysis) trend extraction (Rssa).
#
# PIT convention (verbatim, plan-mandated): decision t: inputs <= t-1; earns
# r[t+1].
#
# NEW hypothesis vs the retired wavelet sleeve (`r_strategies/retired/
# wavelet_multiscale_trend.R`, amnestied 2026-07-18): this sleeve extracts a
# trend via EIGENTRIPLE reconstruction of a trajectory-matrix decomposition
# (SSA groups the top singular components of a Hankel embedding), NOT via a
# multiscale wavelet band-pass filter. Different decomposition basis (data-
# adaptive singular vectors vs fixed wavelet basis functions), same theme
# ("trend"), a genuinely distinct entrant, not a rebuild of the retired one.
#
# Package-verification findings (recorded here per the T6 spec, so a future
# reader doesn't have to re-derive them):
#   - Rssa 1.1 is pinned WITHOUT the fftw system dependency (see
#     scripts/install_r_worker_deps.sh + docs/runbooks/
#     rstrat_wave2_p1_packages.md): `ssa()`'s default `svd.method = "auto"`
#     decomposition path does not require the fftw system library -- verified
#     locally by `library(Rssa)` loading clean and `ssa()` running end-to-end
#     on this machine without it. This sleeve never sets `svd.method =
#     "propack"` (the one method with a harder fftw dependency).
#   - CENTERING: `formals(Rssa::ssa)` shows `column.projector = "none"` and
#     `row.projector = "none"` as the DEFAULTS -- i.e. plain (uncentered) 1D
#     SSA is what `ssa(x, L, neig)` runs out of the box. Centering variants
#     ("SSA with centering" / "double centering") are opt-in via explicitly
#     passing `column.projector = "centering"` (and `row.projector =
#     "centering"` for double centering) -- see `?Rssa::ssa`'s Details. Since
#     centering is OFF by default, there is nothing to force off; this
#     sleeve rebases each historical input window to a fixed zero origin, then
#     calls `ssa(x, L = <see below>, neig = <see below>)` with no projector
#     arguments. The decomposition therefore remains the uncentered default,
#     while its eigentriple selection cannot depend on an arbitrary log-price
#     intercept.
#
# Signal:
#   Index log-price series: rstrat_market_index() returns per-date returns
#   (SIGNAL only, never the return source -- rstrat_scaled_ew_book's own
#   header: its per-date coverage floor can select a different constituent
#   set than this script's own panel, breaking Sigma w*r == return). The
#   log-price level is built by cumulating those returns:
#     log_price[t] = cumsum(log1p(ret))[t]
#   (mathematically log(cumprod(1+ret)) == rstrat_market_index's own `price`
#   column in log space, but computed directly from `ret` per the spec's
#   explicit convention rather than taking log() of the `price` column).
#
#   Rolling window, refit every REFIT_EVERY = 21 bars, KEYED ON DECISION DATE
#   (the sleeve's own panel date sequence -- the same decision-date axis
#   `rstrat_scaled_ew_book` consumes), exposure carried STALE (unchanged)
#   between refits -- no daily re-decomposition:
#     - at each refit's decision date t, "t-1" is the immediately preceding
#       panel decision date; avail = count of index log-price points with
#       index date <= that t-1 (PIT: never look past t-1).
#     - PRODUCTION sizing: avail >= 252 -> window = 252, L = 126 (the spec's
#       `ssa(x, L = 126, neig = 8)`) -- 252x126 is the textbook L=N/2
#       separability sizing for SSA's trajectory matrix. (T6 review note: an
#       earlier plan-amendment pass had drifted this to a 504-bar window
#       while leaving L=126 unchanged -- a non-standard L/N=0.25 aspect ratio
#       -- and the first sleeve implementation followed that drift. Corrected
#       here to 252/126 = L=N/2, matching the plan.)
#     - SMALL-PANEL FALLBACK (plan-mandated thin-data convention -- rather
#       than gating the whole sleeve behind a floor the synthetic test panel
#       can't reach, shrink gracefully): when avail < 252, window =
#       max(126, avail - 1) and L = round(window / 2) (the production ratio,
#       126 = 252/2 = L=N/2, held constant as the window shrinks). `neig = 8`
#       is unchanged in both regimes -- even the floor window (126) with
#       L = round(126/2) = 63 leaves min(L, K) = 63 eigentriples available,
#       comfortably above 8. On the ~260-business-day synthetic test panel,
#       avail crosses 252 near the END of the panel (roughly the last 1-2
#       refits, REFIT_EVERY=21 apart) -- so the PRODUCTION 252/126 sizing
#       path is actually exercised there, not just the shrunk-window
#       fallback; only the EARLY refits (avail < 252) take the fallback
#       branch. (Under the prior, incorrect 504-bar window this branch was
#       unreachable on that panel -- see the report's determinism re-check
#       for a dedicated ~700-bar panel that holds the production branch
#       throughout.)
#     - a floor below the fallback's own minimum (avail < 126, i.e. not even
#       enough history to fill the SHRUNK window) is INSUFFICIENT DATA for
#       that refit: skip it, carrying the previous refit's exposure forward
#       (or the initial flat 0 if no refit has yet succeeded) -- same
#       never-a-partial-fallback convention as every other refit-based
#       sleeve in this wave (T7/T8/T9).
#     - rebase the selected PIT window to `x - x[1]`, then run
#       `Rssa::ssa(x, L = <window/2>, neig = 8)` (default non-centered
#       decomposition, see above) -> `reconstruct(s, groups = list(1:2))`'s
#       single component (unnamed group -> "F1") is the smooth trend, one
#       value per window point. Rebasing changes neither the input returns nor
#       the input price-series slope; reconstructed slopes intentionally may
#       change because the arbitrary intercept no longer selects eigentriples.
#     - slope = OLS coefficient of the trend's LAST 5 in-window points
#       against 1:5 (least-squares slope over the tail, more robust to
#       single-point noise than a raw two-point difference).
#     - exposure = 1 (long) when that slope > 0, else 0 (flat). A
#       non-finite slope (SSA/reconstruct error, or a degenerate fit) is
#       treated exactly like insufficient data: skip this refit, carry the
#       previous exposure (or the initial 0) forward.
#
# Book + returns: rstrat_scaled_ew_book (T4) over THIS script's own
# rstrat_panel is the sole source -- never reconciled against
# rstrat_market_index directly (see above). weights_list/returns come from
# the SAME w[] vector in the SAME pass -- no reconstructed second path.
#
# Deterministic -- SSA's decomposition and OLS slope are both non-stochastic,
# so no rstrat_seed() call.
suppressMessages(library(Rssa))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

SSA_WINDOW_FULL  <- 252L   # production SSA window, bars, ending t-1
SSA_L_FULL       <- 126L   # production window length L (= window/2 = N/2)
SSA_WINDOW_FLOOR <- 126L   # small-panel fallback floor -- never shrink below this
SSA_NEIG         <- 8L     # eigentriples requested (both regimes)
REFIT_EVERY      <- 21L    # refit cadence, bars, keyed on decision date
SLOPE_TAIL       <- 5L     # trailing in-window points used for the slope test

# MIN_PANEL_DATES: a basic sanity floor on the sleeve's OWN return panel, NOT
# the production 252-window + 21-bar-cadence requirement (that full
# requirement needs roughly window + one refit cadence, i.e. ~270-280 usable
# panel dates, before a single PRODUCTION-sized refit -- window=252, L=126 --
# could ever complete). This sleeve ALSO implements the small-panel fallback
# above (window shrinks to max(126, avail-1) with L = round(window/2)), so
# it does not need to gate behind that floor: this constant only guards
# against a truly degenerate panel (a handful of dates, not even enough to
# start the refit loop), the same role MIN_PANEL_DATES plays in
# range_vol_timing.R.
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

# --- Index log-price series (SIGNAL only -- never the return source). ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
idx_logp  <- cumsum(log1p(idx$ret))
idx_dates <- idx$date

# One refit's SSA trend-slope signal. `pos` is the last index-history
# position with idx_dates[pos] <= t-1 (PIT-safe: never reads past pos).
# Returns 1 (long), 0 (flat), or NA_real_ (insufficient data / fit failure --
# caller carries the previous exposure forward on NA, never a partial
# fallback).
ssa_trend_signal <- function(idx_logp, pos) {
  avail <- pos
  if (avail < SSA_WINDOW_FLOOR) return(NA_real_)
  if (avail >= SSA_WINDOW_FULL) {
    window_eff <- SSA_WINDOW_FULL
    l_eff <- SSA_L_FULL
  } else {
    window_eff <- max(SSA_WINDOW_FLOOR, avail - 1L)
    l_eff <- max(2L, as.integer(round(window_eff / 2)))
  }
  x <- idx_logp[(pos - window_eff + 1L):pos]
  x <- x - x[1L]  # fixed origin: equivalent return histories decompose identically
  trend <- tryCatch({
    s <- Rssa::ssa(x, L = l_eff, neig = SSA_NEIG)
    r <- Rssa::reconstruct(s, groups = list(1:2))
    as.numeric(r[[1]])
  }, error = function(e) NULL)
  if (is.null(trend) || length(trend) < SLOPE_TAIL || anyNA(trend)) return(NA_real_)
  tail_trend <- utils::tail(trend, SLOPE_TAIL)
  slope <- tryCatch(
    stats::coef(stats::lm(tail_trend ~ seq_along(tail_trend)))[[2]],
    error = function(e) NA_real_
  )
  if (!is.finite(slope)) return(NA_real_)
  if (slope > 0) 1 else 0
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
    sig <- if (!is.na(pos) && pos >= 1L) ssa_trend_signal(idx_logp, pos) else NA_real_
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
