#!/usr/bin/env Rscript
# Strategy: Bayesian structural-time-series trend timing (bsts).
#
# Genuine R edge: bsts fits a full Bayesian local-linear-trend state-space model
# by MCMC, so the drift (trend slope) is inferred WITH its posterior uncertainty
# rather than as a point estimate — the one-step-ahead posterior predictive gives
# both a mean (direction) and a distribution (P[next return > 0], the conviction).
# We time the equal-weight index long/short by that trend: exposure = sign(mean)
# scaled by |2·P[up] − 1|, so a diffuse posterior parks us near flat and a sharp
# one leans in. Refit on a 21d cadence (MCMC is expensive); hold between refits.
#
# Position_{t} = sign(E[y_t | 1..t-1]) · |2·P[y_t>0 | 1..t-1] − 1|  ∈ [−1, 1];
# realized as pos[t] · ret[t]  (pos[t] uses ONLY returns through t-1 — no peek).

suppressMessages(library(bsts))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L            # rolling window for the bsts fit (~1 trading year of drift)
REFIT_EVERY <- 21L   # re-fit cadence — bsts MCMC is not cheap; hold pos between
NITER <- 300L        # MCMC draws (modest; the trend posterior stabilizes fast)
BURN <- 60L          # discard first 20% of draws as burn-in
SEED <- 4242L        # fixed seed → reproducible MCMC forecast

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)
# Model log-returns (more Gaussian / homoscedastic than simple returns); sign of
# the forecast is unchanged, and P[log-ret > 0] == P[simple-ret > 0].
y <- log1p(r)

pos <- rep(0, n)
exposure <- 0        # last good forecast-derived exposure; held between refits
for (t in seq_len(n)) {
  if (t <= W) next
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    win <- y[(t - W):(t - 1L)]                 # PIT: data strictly before day t
    if (all(is.finite(win))) {
      new_exp <- tryCatch({
        ss <- AddLocalLinearTrend(list(), win)
        fit <- bsts(win, state.specification = ss, niter = NITER,
                    seed = SEED, ping = 0)
        pr <- predict(fit, horizon = 1, burn = BURN, quiet = TRUE)
        pred_mean <- as.numeric(pr$mean)[1]
        prob_up <- mean(pr$distribution[, 1] > 0)
        if (!is.finite(pred_mean) || !is.finite(prob_up)) {
          NA_real_
        } else {
          sign(pred_mean) * abs(2 * prob_up - 1)   # direction × conviction ∈ [-1,1]
        }
      }, error = function(e) NA_real_)
      if (is.finite(new_exp)) exposure <- new_exp   # keep last good on a failed fit
    }
  }
  pos[t] <- exposure
}

# Realize: pos[t] (formed from returns through t-1) applied to day-t return.
port <- pos[(W + 1L):n] * r[(W + 1L):n]
rstrat_write_returns(opts$out, idx$date[(W + 1L):n], port)
