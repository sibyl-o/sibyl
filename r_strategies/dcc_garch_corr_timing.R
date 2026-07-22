#!/usr/bin/env Rscript
# Strategy: DCC-GARCH average-correlation regime timing (rmgarch).
#
# Genuine R edge: rmgarch fits Engle's DCC-GARCH (univariate rugarch GARCH(1,1)
# margins + a dynamic conditional-correlation recursion) on a small basket of the
# largest, most-liquid names and FORECASTS the 1-step-ahead correlation matrix —
# a joint second-moment model Python lacks a mature equivalent for. Average
# pairwise conditional correlation is the classic systemic-stress gauge: it is low
# in calm/diversified regimes and spikes when everything moves together. We hold
# the equal-weight basket index with exposure HIGH when forecast avg-corr is LOW
# (diversification pays) and cut it toward zero when correlation spikes (systemic).
#
# Signal:   avg_corr_t = mean off-diagonal of DCC 1-step correlation forecast
# Position: pos_t = clip((CORR_HIGH - avg_corr_t) / (CORR_HIGH - CORR_LOW), 0, 1)
# Return:   realized as pos_{t-1} · idx_ret_t (basket equal-weight index).

suppressMessages(library(rmgarch))  # loud non-zero exit if rmgarch/rugarch absent
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

BASKET_N     <- 10L    # target basket size (largest-N liquid names; DCC stays tractable)
MIN_BASKET   <- 4L     # need >=4 aligned names for a meaningful pairwise-corr regime
W            <- 500L   # rolling window for each DCC fit (~2y of daily obs)
REFIT_EVERY  <- 21L    # re-fit cadence — dccfit is expensive; refit ~monthly
MIN_HISTORY  <- 600L   # candidate eligibility: PIT history must exceed W + refit buffer
CORR_LOW     <- 0.30   # avg-corr at/below this => full exposure (calm, diversified)
CORR_HIGH    <- 0.70   # avg-corr at/above this => zero exposure (systemic regime)

no_signal <- function() {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# --- PIT basket selection: largest-N liquid names by avg dollar-volume. -------
# Reads parquet DIRECTLY (rstrat_load_prices drops volume), rows on/before --as-of.
# RANKING is computed ONLY through t0 (the day the first W-window completes): a
# full-sample dollar-volume ranking would put a name whose volume exploded late
# in the sample into the basket for backtest days years earlier — a hindsight
# basket that inflates the backtested PSR (review finding, 2026-07-18). The
# min_len ELIGIBILITY still uses total PIT rows (a data-sufficiency requirement
# of the intersection-aligned DCC panel; residual survivorship documented).
select_basket <- function(data_dir, as_of, n_target, min_len, select_window) {
  cand <- list()
  for (tk in rstrat_universe(data_dir)) {
    # Shared PIT boundary (rstrat_load_ohlcv): date<=as_of + full-bar sanity —
    # the per-file direct read this replaced only sanity-checked close (review
    # consolidation, 2026-07-21).
    df <- rstrat_load_ohlcv(data_dir, tk, as_of)
    if (is.null(df) || nrow(df) < min_len) next
    cand[[tk]] <- df[, c("date", "close", "volume")]
  }
  if (length(cand) < MIN_BASKET) return(character(0))
  # t0 = the select_window-th earliest distinct date across eligible candidates —
  # the first day an estimation window could complete; info <= t0 is PIT for all
  # traded days after it.
  t0 <- rstrat_selection_date(cand, select_window)
  if (is.null(t0)) return(character(0))
  len <- vapply(cand, function(d) sum(d$date <= t0), numeric(1))
  dv <- vapply(cand, function(d) {
    d0 <- d[d$date <= t0, ]
    if (nrow(d0) == 0) return(NA_real_)
    mean(d0$close * d0$volume, na.rm = TRUE)
  }, numeric(1))
  # Rank by through-t0 dollar-volume when measurable, else by through-t0 history.
  key <- if (any(is.finite(dv))) ifelse(is.finite(dv), dv, -Inf) else len
  ord <- order(key, len, decreasing = TRUE)
  head(names(cand)[ord], n_target)
}

# --- 1-step-ahead average pairwise DCC correlation over a return window. ------
# Engle DCC: sGARCH(1,1)-norm margins + DCC(1,1)-mvnorm. eval.se=FALSE skips the
# standard-error pass for speed. Returns the mean off-diagonal of the 1-step
# forecast correlation matrix. Callers wrap this in tryCatch (skip on failure).
dcc_avg_corr <- function(win) {
  n_assets <- ncol(win)
  uspec <- ugarchspec(
    variance.model     = list(model = "sGARCH", garchOrder = c(1, 1)),
    mean.model         = list(armaOrder = c(0, 0), include.mean = TRUE),
    distribution.model = "norm"
  )
  mspec <- multispec(replicate(n_assets, uspec))
  dspec <- dccspec(uspec = mspec, dccOrder = c(1, 1), distribution = "mvnorm")
  fit <- suppressWarnings(
    dccfit(dspec, data = win, fit.control = list(eval.se = FALSE))
  )
  fc <- dccforecast(fit, n.ahead = 1)
  cm <- rcor(fc)                              # list (per roll) of [N,N,ahead] arrays
  if (is.list(cm)) cm <- cm[[1]]
  if (length(dim(cm)) == 3L) cm <- cm[, , 1]
  mean(cm[upper.tri(cm)])
}

basket <- select_basket(opts$data_dir, opts$as_of, BASKET_N, MIN_HISTORY, W)
if (length(basket) < MIN_BASKET) no_signal()

# PIT daily returns per basket name (shared loader: halt-gap guarded), aligned on
# the common (intersection) dates so the DCC sees a complete rectangle, no NAs.
rets <- list()
for (tk in basket) {
  d <- rstrat_load_returns(opts$data_dir, tk, opts$as_of)
  if (is.null(d)) next
  rets[[tk]] <- d
}
if (length(rets) < MIN_BASKET) no_signal()

al <- rstrat_align(rets, "intersect")
if (is.null(al) || nrow(al$mat) < W + REFIT_EVERY || ncol(al$mat) < MIN_BASKET) no_signal()
R <- al$mat
# Intersection alignment guarantees a complete rectangle — assert, don't silently drop.
stopifnot(all(is.finite(R)))

R_dates <- al$dates
idx_ret <- rowMeans(R)                       # equal-weight basket index return
T_n <- nrow(R)

# Each refit's DCC fit is a pure function of its own window (the only cross-
# iteration state, avg_corr carry-forward, is replayed sequentially below) —
# so fit ALL refit windows in parallel across rstrat_cores() (review
# parallelization, 2026-07-21; was ~48 sequential dccfits at seconds each).
refit_ts <- seq.int(W + 1L, T_n)
refit_ts <- refit_ts[(refit_ts - W - 1L) %% REFIT_EVERY == 0L]
ac_list <- parallel::mclapply(refit_ts, function(t) {
  tryCatch(dcc_avg_corr(R[(t - W):(t - 1L), , drop = FALSE]), error = function(e) NA_real_)
}, mc.cores = rstrat_cores())
ac_at <- vapply(ac_list, function(x) {
  if (is.numeric(x) && length(x) == 1L && is.finite(x)) x else NA_real_  # try-error safe
}, numeric(1))
names(ac_at) <- as.character(refit_ts)

pos <- rep(0, T_n)
avg_corr <- NA_real_
for (t in seq_len(T_n)) {
  if (t <= W) next
  # PIT: each refit used only the window ending at t-1 (computed above); the
  # carry-forward replay preserves the exact sequential semantics — a failed
  # refit keeps the previous block's avg_corr, never fabricates.
  key <- as.character(t)
  if (key %in% names(ac_at) && is.finite(ac_at[[key]])) avg_corr <- ac_at[[key]]
  if (!is.finite(avg_corr)) next
  # HIGH exposure when correlation LOW; scale linearly to 0 as it spikes.
  pos[t] <- max(min((CORR_HIGH - avg_corr) / (CORR_HIGH - CORR_LOW), 1), 0)
}

# Realize pos_{t-1} · idx_ret_t: pos[t] uses data through t-1, applied to day t.
port <- pos[seq_len(T_n - 1L)] * idx_ret[2:T_n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, T_n - 1L)
rstrat_write_returns(opts$out, R_dates[keep + 1L], port[keep])
