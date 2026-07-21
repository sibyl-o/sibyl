#!/usr/bin/env Rscript
# Strategy: fractionally-integrated (ARFIMA) long-memory index timer (fracdiff).
#
# R edge: the `fracdiff` package is the reference implementation of ARFIMA — it
# ships BOTH a semiparametric long-memory estimator (fdGPH, the Geweke-Porter-
# Hudak log-periodogram regression) AND an exact-ML ARFIMA(p,d,q) fitter, which
# Python has no maintained equal of. On a rolling window we estimate the index
# log-price's fractional-integration order d via fdGPH, fractionally-difference
# it to the minimal memory-preserving stationary series, fit an ARFIMA(1,d,0),
# and take the SIGN of the exact one-step-ahead forecast as the index exposure.
#
# NOTE (experimental): daily-equity long memory is empirically weak — returns
# carry d ~ 0 — so this forecasts little out-of-sample. It is a research entrant
# for the flywheel to score, not a conviction signal; the comment is the honesty.
#
# Position_t = sign( ARFIMA one-step forecast of the mean-removed (1-B)^delta
# log-price, fit through t-1 ); realized against next-day index return, i.e.
# pos[t-1] * ret[t] (strict point-in-time, no look-ahead).

suppressMessages(library(fracdiff))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 500L            # rolling window: long-memory (fdGPH) estimation needs a long span
REFIT_EVERY <- 21L   # re-fit cadence — fdGPH + exact-ML fracdiff are not cheap (~monthly)
STAT_MARGIN <- 0.45  # target residual order (< 0.5) → difference to the EDGE of stationarity,
#                      preserving maximal long memory (López de Prado FFD shortcut)
D_FLOOR <- 0.0       # never fractionally-INTEGRATE (negative diff); minimal diff is 0

# AR(inf) weights of the fractional-difference filter (1-B)^d: b_0=1,
# b_k = b_{k-1} * (k-1-d)/k. Decay ~ k^{-1-d}, so window-length truncation is safe.
frac_weights <- function(d, L) {
  w <- numeric(L)
  w[1] <- 1
  if (L >= 2L) for (k in 2:L) w[k] <- w[k - 1L] * ((k - 2L) - d) / (k - 1L)
  w
}

# Exact one-step-ahead ARFIMA(1,d,0) forecast of a rolling log-price window.
# Two-stage: (1) fdGPH order of log-price → fractionally-difference to a stationary,
# memory-preserving series `fd`; (2) fit ARFIMA(1,d,0) on `fd` and forecast fd_{T+1}.
# Returns the forecast (a finite scalar) or NA on any degeneracy — NEVER a fabricated
# value; the caller flattens exposure to 0 when NA.
forecast_fd <- function(logp) {
  if (!all(is.finite(logp)) || length(logp) < 32L) return(NA_real_)

  # (1) semiparametric long-memory order of the log-price level (equity prices ~ I(1)).
  d_gph <- fdGPH(logp)$d
  if (!is.finite(d_gph)) return(NA_real_)

  # (1b) minimal memory-preserving stationary differencing order: bring the residual
  #      integration order to ~STAT_MARGIN (< 0.5) so `fd` is stationary yet retains
  #      the most memory. diffseries() mean-corrects internally.
  delta <- min(max(d_gph - STAT_MARGIN, D_FLOOR), 1)
  fd <- diffseries(logp, delta)
  mu <- mean(fd)
  fdc <- fd - mu                     # fracdiff assumes a mean-zero series
  if (!all(is.finite(fdc)) || stats::sd(fdc) <= 0) return(NA_real_)

  # (2) exact-ML ARFIMA(1, d, 0) on the stationary series.
  fit <- fracdiff(fdc, nar = 1L, nma = 0L)
  d_fit <- fit$d
  phi <- if (length(fit$ar) >= 1L && is.finite(fit$ar[1L])) fit$ar[1L] else 0
  if (!is.finite(d_fit)) return(NA_real_)

  # (2b) exact one-step forecast. Let z_t = (1-B)^d_fit fdc_t; the ARFIMA(1,d,0)
  #      whitens to AR(1): z_t = phi z_{t-1} + e_t. With z_{T+1} = fdc_{T+1} + S
  #      (S = predictable part) and E[z_{T+1}] = phi z_T:
  #          E[fdc_{T+1}] = phi * z_T - S.
  L <- length(fdc)
  b <- frac_weights(d_fit, L)        # b[1] = b_0 = 1
  fdc_rev <- rev(fdc)                # most-recent first: fdc_rev[k] = fdc_{T-(k-1)}
  z_T <- sum(b * fdc_rev)                          # (1-B)^d_fit fdc at time T
  S   <- sum(b[2:L] * fdc_rev[1:(L - 1L)])         # sum_{k>=1} b_k fdc_{T+1-k}
  fc  <- phi * z_T - S
  if (!is.finite(fc)) return(NA_real_)
  fc
}

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  # Too thin to estimate long memory — a valid no-signal result, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
logp <- log(idx$price)
n <- length(r)

pos <- rep(0, n)
cur_pos <- 0
for (t in seq_len(n)) {
  if (t <= W) next
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    win <- logp[(t - W):(t - 1L)]                 # PIT: fit through t-1, forecast t
    fc <- tryCatch(forecast_fd(win), error = function(e) NA_real_)
    # Only a finite forecast updates exposure; a failed fit flattens to 0 (never fabricate).
    cur_pos <- if (is.finite(fc)) sign(fc) else 0
  }
  pos[t] <- cur_pos
}

# Realize pos[t-1] * ret[t]: yesterday's position (built from data <= t-2) earns
# today's index return. Strictly point-in-time — the position never sees ret[t].
port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
