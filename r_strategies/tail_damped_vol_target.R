#!/usr/bin/env Rscript
# Strategy: tail-damped GARCH-t vol target (rugarch).
#
# PIT convention (verbatim, matching the established T5/T6 codebase convention): decision t: inputs <= t-1; earns
# r[t+1].
#
# AMENDED at T1 (plan note, verbatim): `GAS` (the originally-planned package
# for this sleeve) is archived off CRAN 2025-12-19; per the plan's own
# archival rule we do not pin archived tarballs. The HYPOTHESIS -- vol target
# damped by conditional tail thickness -- is preserved via `rugarch`, already
# wave-1-pinned and maintained (see `garch_vol_target.R`). No new package pin.
#
# NEW hypothesis vs wave-1 `garch_vol_target.R` (rugarch eGARCH-std, vol-target
# ONLY -- position size is purely inverse-sigma, direction from momentum) --
# the delta here is the TAIL-DAMPING factor: this sleeve is always LONG-only
# (no momentum/direction leg at all) and additionally scales exposure down as
# the fitted Student-t degrees-of-freedom estimate (nu_hat) falls, i.e. as the
# conditional return distribution grows fatter tails. Also distinct from the
# originally-planned GAS implementation (package archived -- see above; that
# design would have used a GAS-filtered time-varying scale/shape recursion
# instead of a periodically-refit sGARCH-std fit).
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))
suppressMessages(library(rugarch))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

GARCH_WINDOW_FULL  <- 504L   # production GARCH-t fit window, bars, ending t-1
GARCH_WINDOW_FLOOR <- 252L   # small-panel fallback floor -- below this, flat
REFIT_EVERY        <- 21L    # refit cadence, bars, keyed on decision date
TARGET_VOL_ANN     <- 0.10   # annualized vol target
NU_FLOOR           <- 4      # nu_hat <= NU_FLOOR -> tail-damping factor 0 (flat)
NU_SPAN            <- 6      # tail-damping factor ramps to 1 over (NU_FLOOR, NU_FLOOR+NU_SPAN]

# MIN_PANEL_DATES: a basic sanity floor on the sleeve's OWN return panel (the
# rstrat_scaled_ew_book book/return source), NOT the GARCH fit's own
# 504-bar/252-bar-floor window requirement -- that is handled entirely inside
# garch_exposure_signal()'s own small-panel fallback (below GARCH_WINDOW_FLOOR
# a refit is simply skipped and the previous exposure carried forward, same
# convention as ssa_trend.R/T6). This constant only guards against a truly
# degenerate panel -- a handful of dates, not even enough to start the refit
# loop -- the same role MIN_PANEL_DATES plays in range_vol_timing.R/ssa_trend.R.
MIN_PANEL_DATES <- 30L

# The sleeve's OWN panel -- the sole book/return source (T4 book helper).
# Never reconciled against rstrat_market_index (see below).
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel) || length(panel$dates) < MIN_PANEL_DATES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}

# --- Index return series (SIGNAL only -- never the return source;
# rstrat_scaled_ew_book's own header: its per-date coverage floor can select a
# different constituent set than this script's own panel, breaking
# Sigma w*r == return). ---
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
idx_ret   <- idx$ret
idx_dates <- idx$date

spec <- ugarchspec(
  variance.model = list(model = "sGARCH"),
  mean.model = list(armaOrder = c(0, 0), include.mean = TRUE),
  distribution.model = "std"
)

# One refit's tail-damped vol-target exposure. `pos` is the last index-history
# position with idx_dates[pos] <= t-1 (PIT-safe: never reads past pos).
# Returns a finite exposure in [0, 1], or NA_real_ (insufficient data / fit
# non-convergence / forecast failure -- caller carries the previous refit's
# result forward on NA, i.e. "reuse previous refit's fit", never a
# partial/hand-rolled fallback).
garch_exposure_signal <- function(idx_ret, pos, spec) {
  avail <- pos
  if (avail < GARCH_WINDOW_FLOOR) return(NA_real_)
  window_eff <- if (avail >= GARCH_WINDOW_FULL) {
    GARCH_WINDOW_FULL
  } else {
    max(GARCH_WINDOW_FLOOR, avail - 1L)   # small-panel fallback (thin-data convention)
  }
  win <- idx_ret[(pos - window_eff + 1L):pos]
  fit <- tryCatch(
    ugarchfit(spec, win, solver = "hybrid",
              solver.control = list(rseed = 20260724L)),  # rseed: gosolnp (hybrid's last-resort fallback) seeds from wall-clock when unset — a fired fallback would break vintage reproducibility; solver.control$rseed is the only lever that reaches it (verified in rugarch internals, T7 review)
    error = function(e) NULL
  )
  if (is.null(fit) || fit@fit$convergence != 0) return(NA_real_)
  fc <- tryCatch(ugarchforecast(fit, n.ahead = 1), error = function(e) NULL)
  if (is.null(fc)) return(NA_real_)
  # rugarch's sigma() IS the one-step-ahead conditional standard deviation
  # (not a Student-t SCALE parameter needing a nu/(nu-2) correction) --
  # annualize directly.
  sigma_hat <- suppressWarnings(as.numeric(sigma(fc))[1])
  nu_hat <- tryCatch(suppressWarnings(as.numeric(coef(fit)[["shape"]])), error = function(e) NA_real_)
  if (!is.finite(sigma_hat) || sigma_hat <= 0 || !is.finite(nu_hat)) return(NA_real_)
  sigma_ann <- sigma_hat * sqrt(252)
  vol_scale  <- min(max(TARGET_VOL_ANN / sigma_ann, 0), 1)
  # nu_hat <= NU_FLOOR -> 0 (flat); ramps linearly to 1 by NU_FLOOR + NU_SPAN.
  tail_scale <- min(max((nu_hat - NU_FLOOR) / NU_SPAN, 0), 1)
  vol_scale * tail_scale
}

# --- Exposure w[t], keyed by DECISION date (panel$dates as character), fed
# STRAIGHT into rstrat_scaled_ew_book below -- the same vector this loop
# builds, no second/reconstructed code path. Refit every REFIT_EVERY bars;
# between refits (and on a non-converging refit attempt) the exposure is
# carried STALE (unchanged) -- "reuse previous refit's fit". FIRST fit fails
# -> flat (0) until one converges. ---
n_dates <- length(panel$dates)
w <- stats::setNames(rep(NA_real_, n_dates), as.character(panel$dates))
last_exposure <- 0   # flat until the first successful refit (never-a-partial-fallback convention)
for (i in 2:n_dates) {
  refit_now <- ((i - 2L) %% REFIT_EVERY) == 0L
  if (refit_now) {
    tm1 <- panel$dates[i - 1L]
    matches <- which(idx_dates <= tm1)
    pos <- if (length(matches) == 0L) NA_integer_ else max(matches)
    sig <- if (!is.na(pos) && pos >= 1L) garch_exposure_signal(idx_ret, pos, spec) else NA_real_
    if (is.finite(sig)) last_exposure <- sig
    # else: leave last_exposure unchanged -- reuse the previous refit's fit
    # (or the initial flat 0 if no refit has succeeded yet)
  }
  w[[i]] <- last_exposure
}

book <- rstrat_scaled_ew_book(panel, w)
rstrat_write_returns(opts$out, book$dates, book$returns)
if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, book$weights_list)
}
