#!/usr/bin/env Rscript
# Strategy: cross-asset lead-lag via vector autoregression (vars::VAR).
#
# Genuine R edge: vars implements the canonical VAR with proper estimation and
# forecasting; statsmodels' VAR exists but vars is the maturer, more widely
# validated reference (lag selection, restrictions, Granger machinery). The
# 1-step VAR forecast IS the cross-asset lead-lag signal — yesterday's moves in
# one name carry predictive content for another's next-day return that a
# univariate model can't see.
#
# Construction (PIT, daily-refit): each day fit VAR(1) on the trailing window of
# a small liquid basket, forecast the next day's return per asset, and hold the
# predicted sign (equal gross across the basket); realize against next-day.

suppressMessages(library(vars))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L        # trailing estimation window
N_ASSETS <- 10L  # keep the VAR small: params ≈ N² · p, so a tight basket
LAG <- 1L        # 1-day lead-lag (interpretable; daily refit keeps it current)

# Aligned daily-return matrix for the N longest-history names. Per-ticker
# frames come from rstrat_load_returns (PIT + halt-gap guarded: multi-day
# gap returns are DROPPED, not spliced in as 1-day moves). Rows are dated at
# the return's REALIZATION date — this file's original convention, unchanged.
# The W + 1L returns floor == the original W + 2L price-row floor.
series <- list()
for (t in rstrat_universe(opts$data_dir)) {
  d <- rstrat_load_returns(opts$data_dir, t, opts$as_of)
  if (is.null(d) || nrow(d) < W + 1L) next
  series[[t]] <- d
}
# PIT basket selection: rank history ONLY through the first estimation window's
# completion date — ranking through --as-of selects on post-t survival (leak).
t0 <- rstrat_selection_date(series, W)
if (is.null(t0)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
series <- rstrat_cap_by_history(series, N_ASSETS, t0)
if (length(series) < 3) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# Complete rectangle across the capped basket (align AFTER the cap): only
# dates on which EVERY basket name has a gap-guarded return survive.
aligned <- rstrat_align(series, "intersect")
if (is.null(aligned) || length(aligned$dates) < W + 21L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- aligned$dates
R <- aligned$mat
n <- nrow(R)

port_dates <- as.Date(character(0))
port_rets <- numeric(0)
for (d in (W + 1L):n) {
  est <- R[(d - W):(d - 1L), , drop = FALSE]  # returns strictly before day d
  if (any(!is.finite(est))) next
  fit <- tryCatch(VAR(est, p = LAG, type = "const"), error = function(e) NULL)
  if (is.null(fit)) next
  fc <- tryCatch(predict(fit, n.ahead = 1)$fcst, error = function(e) NULL)
  if (is.null(fc)) next
  preds <- vapply(fc, function(m) m[1, "fcst"], numeric(1))  # 1-step forecast per asset
  pos <- sign(preds) / length(preds)                          # equal-gross, sign-only
  realized <- R[d, ]
  if (any(!is.finite(realized))) next
  port_dates <- c(port_dates, all_dates[d])
  port_rets <- c(port_rets, sum(pos * realized))
}

rstrat_write_returns(opts$out, port_dates, port_rets)
