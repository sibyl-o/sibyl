#!/usr/bin/env Rscript
# Strategy: threshold-VECM asymmetric cointegration pairs (tsDyn::TVECM).
#
# Genuine R edge: tsDyn::TVECM fits a THRESHOLD vector error-correction model —
# a two-regime cointegration model whose error-correction speed differs ABOVE vs
# BELOW a fitted spread threshold. Python has no vetted TVECM (statsmodels stops
# at a symmetric VECM). Many equity pairs revert asymmetrically (a stretched
# spread snaps back fast; a mildly-off spread drifts), so a symmetric Johansen
# hedge (our shipped cointegration_basket.R) mis-times entries. We trade a pair
# ONLY while the spread sits in its FAST-adjusting regime, and size the reversion
# by that regime's own error-correction coefficient.
#
# Construction (PIT, rolling; refit ~monthly):
#   * Estimation window W (trailing): rank candidate pairs by |return corr|,
#     screen each with a quick Engle-Granger residual DF t-stat (cointegration),
#     then fit TVECM(lag=1, nthresh=1) on the log-price pair. Recover beta
#     (ECT = logp1 - beta*logp2), the fitted threshold, and each regime's ECT
#     adjustment coefficients a1,a2. The spread's regime-specific reversion is
#     phi_reg = a1_reg - beta*a2_reg (the AR(1) coef of the spread in that
#     regime; phi<0 == reverting). The FAST side is the more-negative phi.
#   * Trade window T (next, out-of-sample): each day, place yesterday's spread
#     s_{t-1} into its regime (vs the fitted threshold). If that regime is the
#     fast-adjusting (more-negative-phi) side AND reverting, take a z-scored
#     mean-reversion position on the spread, scaled by |phi_reg|; else stay flat.
#     Equal-weight per-pair spread PnL -> one daily portfolio return. Roll.
#
# NOTE (honest framing): daily-equity cointegration edges are thin and the fast
# regime is occupied only intermittently, so this is a RESEARCH sleeve for the
# flywheel to score, not an expected-alpha claim.

suppressMessages(library(tsDyn))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L            # estimation window (~1y) for the EG screen + TVECM fit
T_TRADE <- 21L       # out-of-sample trade window before re-estimation (~monthly refit)
MAX_UNIVERSE <- 60L  # cap names (TVECM's beta x threshold grid is not cheap)
N_CANDIDATES <- 30L  # top |corr| pairs to EG-screen + TVECM per window
MAX_PAIRS <- 8L      # cointegrated fast-regime pairs to trade per window
EG_TSTAT_MAX <- -2.8 # Engle-Granger residual DF t-stat screen (~10% region, 2 series)
Z_CAP <- 2.0         # z-score clip for the mean-reversion position
PHI_REF <- 0.20      # |phi| that maps to full size (regime-coef sizing normalizer)
NGRID <- 30L         # TVECM beta/threshold grid density (speed vs resolution)

# Aligned log-price panel over the full PIT history for a capped universe.
tickers <- rstrat_universe(opts$data_dir)
series <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < W + T_TRADE) next
  series[[t]] <- data.frame(date = px$date, logp = log(px$close))
}
# Keep the LONGEST-history names so the common-date axis spans the full sample.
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

# Complete-rectangle alignment of the CAPPED frames (shared scaffold; align
# AFTER the cap so short-history names can't collapse the common-date axis).
# No gap guard here: these are log-price LEVELS — diffs are taken below on the
# aligned axis, exactly as before.
aligned <- rstrat_align(series, "intersect")
if (is.null(aligned) || length(aligned$dates) < W + T_TRADE) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- aligned$dates
P <- aligned$mat
# Row-date convention: P rows are LEVEL dates (not rstrat_panel's realization-
# dated returns). R = diff(P) keeps the file's original offset — row k is the
# return realized on day k+1, so R[d - 1L, ] below is the return INTO day d.
R <- diff(P)  # log returns; row k = return realized on day k+1 (into day k+1)

# Quick Engle-Granger cointegration screen: OLS logp1 ~ logp2 over the window,
# then a Dickey-Fuller regression of the residual — return the DF t-stat on the
# lagged level (more negative == stronger stationarity == cointegrated). NA on a
# degenerate fit so the caller drops the pair.
eg_df_tstat <- function(pa, pb) {
  fit <- tryCatch(stats::lm(pa ~ pb), error = function(e) NULL)
  if (is.null(fit)) return(NA_real_)
  e <- as.numeric(stats::residuals(fit))
  n <- length(e)
  if (n < 20) return(NA_real_)
  de <- diff(e)
  el <- e[-n]
  dreg <- tryCatch(stats::lm(de ~ el), error = function(e) NULL)
  if (is.null(dreg)) return(NA_real_)
  sm <- tryCatch(summary(dreg)$coefficients, error = function(e) NULL)
  if (is.null(sm) || !("el" %in% rownames(sm))) return(NA_real_)
  as.numeric(sm["el", "t value"])
}

port_dates <- as.Date(character(0))
port_rets <- numeric(0)

start <- W + 1L
while (start + T_TRADE - 1L <= nrow(P)) {
  est_idx <- (start - W):(start - 1L)
  trade_idx <- start:(start + T_TRADE - 1L)
  est_R <- R[est_idx[-1] - 1L, , drop = FALSE]  # returns within the estimation window

  # Candidate pairs by absolute return correlation.
  cc <- suppressWarnings(stats::cor(est_R, use = "pairwise.complete.obs"))
  cc[lower.tri(cc, diag = TRUE)] <- NA
  ord <- order(abs(cc), decreasing = TRUE, na.last = NA)
  ord <- head(ord, N_CANDIDATES)
  nr <- nrow(cc)

  kept <- list()
  for (k in ord) {
    j <- ((k - 1L) %/% nr) + 1L
    i <- ((k - 1L) %% nr) + 1L
    pa <- P[est_idx, i]; pb <- P[est_idx, j]
    if (any(!is.finite(pa)) || any(!is.finite(pb))) next

    # 1) Engle-Granger stationarity screen on the OLS spread residual.
    tstat <- tryCatch(eg_df_tstat(pa, pb), error = function(e) NA_real_)
    if (!is.finite(tstat) || tstat > EG_TSTAT_MAX) next

    # 2) Threshold-VECM fit on the confirmed pair.
    dat <- cbind(pa, pb); colnames(dat) <- c("y1", "y2")
    tv <- tryCatch(
      suppressWarnings(TVECM(dat, lag = 1, nthresh = 1, trim = 0.10,
                             ngridBeta = NGRID, ngridTh = NGRID,
                             plot = FALSE, trace = FALSE)),
      error = function(e) NULL
    )
    if (is.null(tv)) next
    beta <- suppressWarnings(as.numeric(tv$model.specific$beta)[1])
    th <- suppressWarnings(as.numeric(tv$model.specific$Thresh)[1])
    Bd <- tv$coefficients$Bdown
    Bu <- tv$coefficients$Bup
    if (!is.finite(beta) || !is.finite(th) || is.null(Bd) || is.null(Bu)) next
    # Column 1 is always the ECT adjustment; row 1 = y1 eqn, row 2 = y2 eqn.
    a1d <- Bd[1, 1]; a2d <- Bd[2, 1]
    a1u <- Bu[1, 1]; a2u <- Bu[2, 1]
    if (any(!is.finite(c(a1d, a2d, a1u, a2u)))) next
    # Spread AR(1) coef per regime: phi = a1 - beta*a2 (coef of s_{t-1} in ds_t).
    phi_down <- a1d - beta * a2d
    phi_up <- a1u - beta * a2u
    # Need at least one reverting regime; the FAST side is the more-negative phi.
    if (min(phi_down, phi_up) >= 0) next

    # In-window spread stats (reversion target + z scale).
    spread_est <- pa - beta * pb
    mu <- mean(spread_est); sdv <- stats::sd(spread_est)
    if (!is.finite(sdv) || sdv <= 0) next

    kept[[length(kept) + 1L]] <- list(
      i = i, j = j, beta = beta, th = th, mu = mu, sd = sdv,
      phi_down = phi_down, phi_up = phi_up
    )
    if (length(kept) >= MAX_PAIRS) break
  }

  if (length(kept) > 0) {
    for (d in trade_idx) {
      if (d <= 1L) next
      day_rets <- c()
      for (pr in kept) {
        # PIT: yesterday's spread level decides today's regime + position.
        s_prev <- P[d - 1L, pr$i] - pr$beta * P[d - 1L, pr$j]
        if (!is.finite(s_prev)) next
        up <- s_prev > pr$th
        phi_here <- if (up) pr$phi_up else pr$phi_down
        phi_other <- if (up) pr$phi_down else pr$phi_up
        # Enter ONLY on the fast-adjusting side of the threshold, and only if
        # that regime actually reverts (phi_here < 0).
        if (!(phi_here < 0 && phi_here <= phi_other)) next
        z <- (s_prev - pr$mu) / pr$sd
        base <- -max(min(z, Z_CAP), -Z_CAP) / Z_CAP   # in [-1,1]; short a rich spread
        size <- min(abs(phi_here) / PHI_REF, 1.0)      # size by the regime EC coef
        pos <- base * size
        # Realized spread log-return INTO day d (R row d-1), hedge-gross-normalized.
        dspread <- R[d - 1L, pr$i] - pr$beta * R[d - 1L, pr$j]
        if (!is.finite(dspread)) next
        gross <- 1 + abs(pr$beta)
        day_rets <- c(day_rets, pos * dspread / gross)
      }
      if (length(day_rets) > 0) {
        port_dates <- c(port_dates, all_dates[d])
        port_rets <- c(port_rets, mean(day_rets))  # flat pairs contribute 0
      }
    }
  }
  start <- start + T_TRADE
}

rstrat_write_returns(opts$out, port_dates, port_rets)
