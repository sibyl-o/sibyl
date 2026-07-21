#!/usr/bin/env Rscript
# Strategy: GARCH vol-targeted time-series momentum (rugarch).
#
# Genuine R edge: rugarch fits the asymmetric eGARCH (leverage effect — vol rises
# more after down moves) and forecasts conditional variance; Python's arch is
# univariate-symmetric-leaning and weaker on the eGARCH/forecast path. We take a
# time-series-momentum direction and size it INVERSELY to the 1-day eGARCH vol
# forecast, so exposure contracts ahead of turbulent regimes and expands in calm
# ones — vol-targeting with a forward-looking, asymmetry-aware sigma.
#
# Position_{t} = sign(mom_{t-1}) · clip(target_vol / sigma_hat_{t}, 0, 3);
# realized against next-day index return.

suppressMessages(library(rugarch))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 500L            # rolling window for the GARCH fit
REFIT_EVERY <- 21L   # re-fit cadence (ugarchfit is not cheap)
MOM_LOOKBACK <- 60L
TARGET_VOL <- 0.01   # daily target vol (~16% annualized)
POS_CAP <- 3.0

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

spec <- ugarchspec(
  variance.model = list(model = "eGARCH", garchOrder = c(1, 1)),
  mean.model = list(armaOrder = c(0, 0), include.mean = TRUE),
  distribution.model = "std"
)

pos <- rep(0, n)
sigma_hat <- NA_real_
first_active <- NA_integer_   # first day with a usable (converged) vol model
for (t in seq_len(n)) {
  if (t <= W) next
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    win <- r[(t - W):(t - 1L)]
    fit <- tryCatch(
      ugarchfit(spec, win, solver = "hybrid", fit.control = list(scale = 1)),
      error = function(e) NULL
    )
    if (!is.null(fit) && fit@fit$convergence == 0) {
      fc <- tryCatch(ugarchforecast(fit, n.ahead = 1), error = function(e) NULL)
      if (!is.null(fc)) sigma_hat <- as.numeric(sigma(fc))[1]
    }
  }
  if (!is.finite(sigma_hat) || sigma_hat <= 0) next
  if (is.na(first_active)) first_active <- t
  mom <- prod(1 + r[(t - MOM_LOOKBACK):(t - 1L)]) - 1
  scale_pos <- max(min(TARGET_VOL / sigma_hat, POS_CAP), 0)
  pos[t] <- sign(mom) * scale_pos
}

# Emit only from the first day a converged vol model existed. Two review-caught
# defects (2026-07-18): (1) the W-day warm-up prefix was written as literal 0.0
# rows, padding the scored sample; (2) a NEVER-converging fit produced a
# full-length all-zero series with exit 0 — masked non-convergence scored as a
# real flat strategy. Now: no converged fit ever => empty no-signal series.
if (is.na(first_active) || first_active >= n) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
port <- pos[seq_len(n - 1L)] * r[2:n]
keep <- seq.int(first_active, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
