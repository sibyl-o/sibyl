#!/usr/bin/env Rscript
# Strategy: EVT tail-risk-managed market exposure (extRemes GPD/POT).
#
# Genuine R edge: extRemes fits the Generalized Pareto (peaks-over-threshold)
# tail properly; Python's scipy.genpareto has no threshold-selection or
# return-level machinery. We hold the equal-weight market index but SCALE
# exposure down when the model-based 1-day tail VaR thickens — a tail-aware
# alternative to crude vol-targeting that responds to the SHAPE of the left tail,
# not just its variance.
#
# Position_{t} = base_long · clip(target_var / VaR99_{t}, 0, 1), VaR99 from a
# rolling GPD fit to recent losses; realized against next-day index return.

suppressMessages(library(extRemes))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L           # trailing window for the GPD fit
REFIT_EVERY <- 21L  # re-fit the tail cadence
TARGET_VAR <- 0.02  # target 1-day 99% VaR (2%) the sizing normalizes to
P_TAIL <- 0.01

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

# POT 1-day VaR at tail prob p from a GPD fit to losses over threshold u.
gpd_var <- function(losses, p) {
  u <- as.numeric(stats::quantile(losses, 0.90))
  exc <- losses[losses > u]
  if (length(exc) < 15) return(NA_real_)
  fit <- tryCatch(suppressWarnings(fevd(losses, threshold = u, type = "GP", verbose = FALSE)),
                  error = function(e) NULL)
  if (is.null(fit)) return(NA_real_)
  par <- fit$results$par
  sigma <- as.numeric(par["scale"]); xi <- as.numeric(par["shape"])
  if (!is.finite(sigma) || !is.finite(xi) || sigma <= 0) return(NA_real_)
  nu <- length(exc); nn <- length(losses)
  tail_ratio <- (nu / nn) / p
  if (abs(xi) < 1e-6) u + sigma * log(tail_ratio)
  else u + (sigma / xi) * expm1(xi * log(tail_ratio))
}

pos <- rep(0, n)
cur_mult <- 0
for (t in seq_len(n)) {
  if (t <= W) next
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    losses <- -r[(t - W):(t - 1L)]
    v <- gpd_var(losses, P_TAIL)
    cur_mult <- if (is.finite(v) && v > 0) max(min(TARGET_VAR / v, 1), 0) else cur_mult
  }
  # Base long only when the trailing 50d trend is up (don't catch a falling knife).
  trend_up <- prod(1 + r[(t - 50L):(t - 1L)]) > 1
  pos[t] <- if (trend_up) cur_mult else 0
}

# Realized: yesterday's position times today's index return. Emit only
# post-warmup days — the pos=0 warm-up prefix is not a decided-flat position;
# padding the series with 0.0 rows inflates the scored sample (review 2026-07-18).
port <- pos[seq_len(n - 1L)] * r[2:n]
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
