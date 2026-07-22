#!/usr/bin/env Rscript
# Strategy: Johansen cointegration pairs stat-arb (urca::ca.jo).
#
# Genuine R edge: urca's Johansen procedure ships the correct asymptotic
# trace/eigen critical-value tables; statsmodels' coint_johansen is a thin,
# sparsely-maintained port with no proper VECM. We use ca.jo to (a) CONFIRM a
# pair is cointegrated and (b) recover the cointegrating vector (hedge ratio) in
# one step.
#
# Construction (PIT, rolling):
#   * Estimation window W (trailing): rank candidate pairs by return correlation,
#     run ca.jo on each candidate's log-price pair, keep those whose trace stat
#     rejects r=0 at 10%. Record the cointegrating weight γ and the spread's
#     in-window mean/sd.
#   * Trade window T (next, out-of-sample): hold yesterday's mean-reversion
#     position pos = -clip(z_{t-1}, ±2)/2 on each kept pair's gross-normalized
#     spread return; equal-weight across pairs → daily portfolio return. Roll.

suppressMessages(library(urca))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L          # estimation window (trading days)
T_TRADE <- 21L     # out-of-sample trade window before re-estimation
MAX_UNIVERSE <- 80L
N_CANDIDATES <- 40L # top correlated pairs to Johansen-test per window
MAX_PAIRS <- 12L   # cointegrated pairs to trade per window
Z_CAP <- 2.0

# Aligned log-price panel over the full PIT history for a capped universe.
tickers <- rstrat_universe(opts$data_dir)
series <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < W + T_TRADE) next
  series[[t]] <- data.frame(date = px$date, logp = log(px$close))
}
# Keep the LONGEST-history names so the common-date axis spans the full sample
# (a strict intersection over short-history names would collapse it to a year).
# PIT: rank history ONLY through the first estimation window's completion date —
# ranking through --as-of would select on post-t survival (survivorship leak).
t0 <- rstrat_selection_date(series, W)
if (is.null(t0)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
series <- rstrat_cap_by_history(series, MAX_UNIVERSE, t0)
if (length(series) < 4) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# Align the capped log-price frames on their common (intersect) date axis.
# rstrat_align reads each frame's 2nd column, i.e. the logp built above.
aligned <- rstrat_align(series, "intersect")
if (is.null(aligned) || length(aligned$dates) < W + T_TRADE) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- aligned$dates
P <- aligned$mat
# R keeps this file's OWN diff(P) offset convention (NOT rstrat_panel's
# realization-date rows): R[r, ] is the return realized on all_dates[r + 1],
# hence the est_R <- R[est_idx[-1] - 1L, ] slicing and the "R row d-1 = return
# into day d" trade-loop indexing below. Do not re-date these rows.
R <- diff(P) / 1.0  # log returns ≈ diff of log prices

port_dates <- as.Date(character(0))
port_rets <- numeric(0)

start <- W + 1L
while (start + T_TRADE - 1L <= nrow(P)) {
  est_idx <- (start - W):(start - 1L)
  trade_idx <- start:(start + T_TRADE - 1L)
  est_R <- R[est_idx[-1] - 1L, , drop = FALSE]  # returns within estimation window
  # Candidate pairs by absolute correlation.
  cc <- suppressWarnings(cor(est_R, use = "pairwise.complete.obs"))
  cc[lower.tri(cc, diag = TRUE)] <- NA
  ord <- order(abs(cc), decreasing = TRUE, na.last = NA)
  ord <- head(ord, N_CANDIDATES)
  nm <- colnames(P)

  kept <- list()
  for (k in ord) {
    j <- ((k - 1) %/% nrow(cc)) + 1L
    i <- ((k - 1) %% nrow(cc)) + 1L
    pa <- P[est_idx, i]; pb <- P[est_idx, j]
    if (any(!is.finite(pa)) || any(!is.finite(pb))) next
    jo <- tryCatch(ca.jo(cbind(pa, pb), type = "trace", ecdet = "const", K = 2),
                   error = function(e) NULL)
    if (is.null(jo)) next
    # Trace test of r=0 is the LAST teststat vs the 10% critical value.
    ns <- length(jo@teststat)
    if (jo@teststat[ns] <= jo@cval[ns, "10pct"]) next  # not cointegrated
    v <- jo@V[, 1]
    gamma <- v[2] / v[1]
    spread_est <- pa + gamma * pb
    mu <- mean(spread_est); sdv <- stats::sd(spread_est)
    if (!is.finite(sdv) || sdv <= 0) next
    kept[[length(kept) + 1L]] <- list(i = i, j = j, gamma = gamma, mu = mu, sd = sdv)
    if (length(kept) >= MAX_PAIRS) break
  }
  if (length(kept) > 0) {
    for (d in trade_idx) {
      if (d <= 1L) next
      day_rets <- c()
      for (pr in kept) {
        spread_prev <- P[d - 1L, pr$i] + pr$gamma * P[d - 1L, pr$j]
        z_prev <- (spread_prev - pr$mu) / pr$sd
        pos <- -max(min(z_prev, Z_CAP), -Z_CAP) / 2.0
        dspread <- R[d - 1L, pr$i] + pr$gamma * R[d - 1L, pr$j]  # R row d-1 = return into day d
        gross <- 1 + abs(pr$gamma)
        day_rets <- c(day_rets, pos * dspread / gross)
      }
      if (length(day_rets) > 0) {
        port_dates <- c(port_dates, all_dates[d])
        port_rets <- c(port_rets, mean(day_rets))
      }
    }
  }
  start <- start + T_TRADE
}

rstrat_write_returns(opts$out, port_dates, port_rets)
