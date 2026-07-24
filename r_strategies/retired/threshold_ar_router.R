#!/usr/bin/env Rscript
# Strategy: SETAR observable-threshold autoregressive index router (tsDyn).
#
# Genuine R edge: tsDyn::setar fits a self-exciting threshold AR — a regime model
# whose switch is an OBSERVABLE lagged return (distinct from a hidden-state HMM),
# via a conditional-least-squares threshold grid search Python lacks a vetted
# equivalent for. Each regime carries its own AR dynamics, so the one-step
# conditional-mean forecast can flip trend-follow <-> mean-revert as the lagged
# return crosses the fitted threshold. We ROUTE index exposure on the SIGN of that
# forecast, with a vol-scaled dead-zone gating numerically-negligible forecasts.
#
# Regime:   z_t = r_{t-1}  (observable lagged return)  vs fitted threshold th
# Forecast: f_{t+1} = const_{regime} + Sum_k phi_{regime,k} * r_{t-k+1}   (SETAR)
# Signal:   pos_t = sign(f_{t+1})  if |f_{t+1}| >= DEADZONE_K * sigma_t  else 0
# Return:   port_t = pos_{t-1} * ret_t                         (next-day realized)
#
# NOTE (honest framing): daily-equity conditional-mean forecasts are small and the
# fitted threshold is crossed only intermittently, so this is a RESEARCH sleeve for
# the flywheel to score, not an expected-alpha claim.

suppressMessages(library(tsDyn))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 500L           # rolling window for the SETAR fit (~2y of daily obs)
REFIT_EVERY <- 21L  # re-fit cadence (setar's threshold grid search is not cheap — refit monthly)
M <- 2L             # embedding / AR order per regime (short-horizon dynamics, avoids overfitting)
TH_DELAY <- 1L      # regime keyed on r_{t-1} (an observed lagged return); r_t enters as an AR regressor
VOL_WIN <- 60L      # trailing window for the dead-zone vol scale (~1 quarter, responsive)
DEADZONE_K <- 0.05  # gate: ignore |forecast| below 5% of trailing daily vol (numerical-noise floor)

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  # Too little history for a stable rolling SETAR fit — no signal (not an error).
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

# Freeze the fitted 2-regime SETAR into a small param set (const + AR phis per
# regime + threshold). NULL if any coefficient is non-finite (unusable fit).
extract_setar_params <- function(fit, m) {
  cf <- coef(fit)
  th <- tryCatch(as.numeric(getTh(fit)), error = function(e) NA_real_)
  if (!is.finite(th)) th <- suppressWarnings(as.numeric(cf["th"]))
  cL <- as.numeric(cf["const.L"]); cH <- as.numeric(cf["const.H"])
  phiL <- as.numeric(cf[paste0("phiL.", seq_len(m))])
  phiH <- as.numeric(cf[paste0("phiH.", seq_len(m))])
  if (any(!is.finite(c(th, cL, cH, phiL, phiH)))) return(NULL)
  list(th = th, cL = cL, cH = cH, phiL = phiL, phiH = phiH)
}

# One-step-ahead SETAR forecast for r_{t+1} from the FROZEN regime coefficients and
# the CURRENT lags. lags = c(r_t, r_{t-1}, ..., r_{t-M+1}); threshold var = r_{t-TH_DELAY}
# = lags[TH_DELAY+1]. Applying frozen coefs to fresh lags each day gives a genuine
# daily forecast between cadence refits — verified bit-identical to tsDyn::predict on
# the refit day (tsDyn's predict() re-uses the fit's own frozen embedding, so we
# cannot lean on it off the refit day).
setar_forecast <- function(p, lags) {
  thvar <- lags[TH_DELAY + 1L]
  if (thvar > p$th) p$cH + sum(p$phiH * lags) else p$cL + sum(p$phiL * lags)
}

# pos[t] = exposure decided at the close of day t (info through r_t), forecasting
# r_{t+1}; realized below against r_{t+1} — pos_{t-1} * ret_t, no look-ahead.
pos <- rep(0, n)
params <- NULL
for (t in seq_len(n)) {
  if (t < W) next
  # PIT: refit only on the window ENDING at t (data through r_t); carry the last
  # good fit forward on a failed refit (a single bad window doesn't blank the sleeve).
  if ((t - W) %% REFIT_EVERY == 0L) {
    win <- r[(t - W + 1L):t]
    fit <- tryCatch(suppressWarnings(setar(win, m = M, thDelay = TH_DELAY)),
                    error = function(e) NULL)
    if (!is.null(fit)) {
      p <- tryCatch(extract_setar_params(fit, M), error = function(e) NULL)
      if (!is.null(p)) params <- p
    }
  }
  if (is.null(params)) next  # no usable model yet -> stay flat
  lags <- r[t:(t - M + 1L)]  # c(r_t, r_{t-1}, ..., r_{t-M+1}), most-recent-first
  f_hat <- tryCatch(setar_forecast(params, lags), error = function(e) NA_real_)
  if (!is.finite(f_hat)) next
  sig <- stats::sd(r[(t - VOL_WIN + 1L):t])  # trailing daily vol for the dead-zone
  if (!is.finite(sig) || sig <= 0) next
  if (abs(f_hat) >= DEADZONE_K * sig) pos[t] <- sign(f_hat)  # else remains 0 (flat)
}

# Realize yesterday's routed sign against today's index return (one-day-lagged).
port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
