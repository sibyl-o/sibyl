#!/usr/bin/env Rscript
# Strategy: Bayesian stochastic-volatility vol-managed momentum (stochvol).
#
# Genuine R edge: stochvol::svsample fits a fully Bayesian AR(1) stochastic-vol
# model (h_t is a latent random walk with its own innovation, not a deterministic
# GARCH recursion), so sigma_hat integrates over parameter/latent uncertainty and
# is less brittle to a single fat-tailed shock than a plug-in GARCH forecast. We
# take the posterior-mean latest conditional vol and size a time-series-momentum
# direction INVERSELY to it — vol-managed momentum with an SV, not GARCH, sigma.
#
# Position_{t} = sign(mom_{t-1}) · clip(target_vol / sigma_hat_{t}, 0, 3);
# realized against next-day index return (pos[t-1] · ret[t]).

suppressMessages(library(stochvol))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 500L            # rolling window for the SV fit (~2y of daily obs)
REFIT_EVERY <- 21L   # re-fit cadence (svsample MCMC is not cheap — refit monthly)
MOM_LOOKBACK <- 60L  # trailing-momentum window for the direction (~1 quarter)
TARGET_VOL <- 0.01   # daily target vol (~16% annualized)
POS_CAP <- 3.0       # max gross exposure after inverse-vol scaling
DRAWS <- 2000L       # modest posterior draws — enough for a stable last-h mean
BURNIN <- 1000L      # MCMC burn-in discarded before the posterior summary

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

pos <- rep(0, n)
sigma_hat <- NA_real_
for (t in seq_len(n)) {
  if (t <= W) next
  # PIT: refit only on data through t-1; carry sigma_hat forward between refits.
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    win <- r[(t - W):(t - 1L)]
    win <- win - mean(win)  # svsample assumes zero-mean returns; demean the window
    fit <- tryCatch(
      svsample(win, draws = DRAWS, burnin = BURNIN, quiet = TRUE),
      error = function(e) NULL
    )
    if (!is.null(fit)) {
      # $latent is a draws×T matrix of log-vols h; conditional SD = exp(h/2).
      # Posterior mean of the LATEST day's conditional vol is our sigma_hat.
      h_mat <- tryCatch(as.matrix(fit$latent), error = function(e) NULL)
      if (!is.null(h_mat) && ncol(h_mat) >= 1L) {
        sh <- mean(exp(h_mat[, ncol(h_mat)] / 2))
        if (is.finite(sh) && sh > 0) sigma_hat <- sh
      }
    }
  }
  if (!is.finite(sigma_hat) || sigma_hat <= 0) next
  mom <- prod(1 + r[(t - MOM_LOOKBACK):(t - 1L)]) - 1
  scale_pos <- max(min(TARGET_VOL / sigma_hat, POS_CAP), 0)
  pos[t] <- sign(mom) * scale_pos
}

port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
