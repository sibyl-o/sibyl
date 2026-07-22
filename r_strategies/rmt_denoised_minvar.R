#!/usr/bin/env Rscript
# Strategy: RMT-denoised long-only global minimum-variance portfolio (nlshrink).
#
# Genuine R edge: the sample covariance of a wide equity cross-section is a noisy,
# ill-conditioned estimator whose smallest eigenvalues (the ones min-variance
# optimization loves most) are almost pure sampling noise — a min-var optimizer
# pours weight into them and overfits. We denoise the trailing-window covariance
# with Ledoit-Wolf NONLINEAR shrinkage (nlshrink::nlshrink_cov), falling back to
# Marchenko-Pastur eigenvalue clipping, then solve a long-only min-variance QP.
# The denoised Sigma is well-conditioned, so the held portfolio is stable and its
# realized variance actually tracks the estimate — the point of the whole exercise.
#
# Signal:   w = argmin_w w' Sigma_denoised w  s.t. sum(w)=1, w>=0   (rebalanced monthly)
# Return:   port_t = w_{t-1} . r_t            (weights from data <= last rebalance < t)

suppressMessages(library(nlshrink))
suppressMessages(library(quadprog))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L            # trailing window (~1y) for the covariance estimate
REBAL_EVERY <- 21L   # monthly rebalance; hold weights between (nlshrink is not cheap)
MAX_NAMES <- 100L    # cap the cross-section so T/N stays healthy (nlshrink + QP conditioning)
MIN_NAMES <- 10L     # need a real cross-section for diversification to mean anything
RIDGE_FRAC <- 1e-6   # relative PD floor added to Sigma's diagonal before solve.QP

# Marchenko-Pastur eigenvalue clipping on the correlation matrix (RMT fallback):
# eigenvalues below the noise bound lambda+ (rstrat_mp_edge: RMTstat::qmp when
# installed, else the same analytic (1+sqrt(N/T))^2 support edge; sigma^2=1 on a
# correlation matrix) are indistinguishable from noise, so clip them to their
# mean (trace-preserving), reconstruct, and rescale by the sample std devs.
mp_clip_cov <- function(X) {
  Tn <- nrow(X); N <- ncol(X)
  sds <- apply(X, 2, sd)
  if (any(!is.finite(sds)) || any(sds <= 0)) return(NULL)
  C <- tryCatch(cor(X), error = function(e) NULL)
  if (is.null(C) || any(!is.finite(C))) return(NULL)
  eg <- eigen(C, symmetric = TRUE)
  vals <- eg$values
  lambda_plus <- rstrat_mp_edge(N, Tn)
  noise <- vals < lambda_plus
  if (any(noise)) vals[noise] <- mean(vals[noise])
  C_clean <- eg$vectors %*% diag(vals) %*% t(eg$vectors)
  d <- sqrt(diag(C_clean))
  if (any(!is.finite(d)) || any(d <= 0)) return(NULL)
  C_clean <- C_clean / (d %o% d)          # restore unit diagonal
  Sigma <- diag(sds) %*% C_clean %*% diag(sds)
  (Sigma + t(Sigma)) / 2
}

# Nonlinear-shrinkage covariance (primary), MP-clip fallback. NULL on failure.
denoise_cov <- function(X) {
  S <- tryCatch(nlshrink_cov(X), error = function(e) NULL)
  if (!is.null(S) && all(is.finite(S))) return((S + t(S)) / 2)
  mp_clip_cov(X)
}

# Long-only global-minimum-variance weights over a denoised Sigma. NULL on failure.
minvar_weights <- function(Sigma) {
  N <- ncol(Sigma)
  Dmat <- Sigma + diag(RIDGE_FRAC * mean(diag(Sigma)), N)
  Amat <- cbind(rep(1, N), diag(N))       # sum(w)=1 (eq) ; w>=0 (ineq)
  bvec <- c(1, rep(0, N))
  sol <- tryCatch(
    solve.QP(Dmat, dvec = rep(0, N), Amat = Amat, bvec = bvec, meq = 1),
    error = function(e) NULL
  )
  if (is.null(sol)) return(NULL)
  w <- sol$solution
  w[w < 0] <- 0                            # scrub tiny numerical negatives
  s <- sum(w)
  if (!is.finite(s) || s <= 0) return(NULL)
  w / s
}

# --- Build the PIT wide [date x ticker] daily-return matrix --------------------
# rstrat_panel(value="ret") dates each row at the return's REALIZATION date —
# the same convention as the old inline diff(close)/head(close,-1) scaffold
# (row date = px$date[-1]), so the rebalance/hold indexing below is unchanged.
# It also applies the shared halt-gap guard (returns spanning > GAP_MAX_CAL_DAYS
# calendar days are dropped, not spliced in as 1-day moves).
panel <- rstrat_panel(opts$data_dir, opts$as_of, value = "ret", align = "union",
                      min_names = MIN_NAMES)
if (is.null(panel)) {
  # Too thin a cross-section to denoise — a no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat
n <- length(all_dates)
if (n <= W) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# --- Rebalance / hold loop (strict PIT) ---------------------------------------
# Weights are (re)estimated from the window ending at day t and only ever realize
# returns on days > t; the top-of-loop realization uses weights decided at the
# PREVIOUS rebalance (data through <= t-1), so r_t never informs w_t.
port <- rep(0.0, n)     # 0.0 = flat (no position held); helper drops non-finite
w_named <- NULL
for (t in seq_len(n)) {
  # Realize today's return with the currently-held (past-decided) weights.
  if (!is.null(w_named)) {
    cur <- mat[t, names(w_named)]
    ok <- is.finite(cur)
    if (any(ok)) port[t] <- sum(w_named[ok] * cur[ok])
  }
  # Recompute weights on the monthly cadence, using data through day t (applies t+1..).
  if (t >= W && ((t - W) %% REBAL_EVERY == 0L)) {
    win <- mat[(t - W + 1L):t, , drop = FALSE]
    complete <- colSums(is.finite(win)) == W
    nm <- colnames(win)[complete]
    if (length(nm) > MAX_NAMES) {
      # Deterministic, PIT-safe cap: keep the names with the longest history (a
      # seniority/liquidity proxy) — uses data availability only, never returns.
      hist_len <- colSums(is.finite(mat[1:t, nm, drop = FALSE]))
      nm <- nm[order(hist_len, decreasing = TRUE)][1:MAX_NAMES]
    }
    if (length(nm) >= MIN_NAMES) {
      Sigma <- denoise_cov(win[, nm, drop = FALSE])
      if (!is.null(Sigma)) {
        w <- minvar_weights(Sigma)
        if (!is.null(w)) { names(w) <- nm; w_named <- w }
        # On any per-fit failure: keep the previous weights (never fabricate).
      }
    }
  }
}

# Emit only from the first day a position could be held (day after first rebalance).
start <- W + 1L
rstrat_write_returns(opts$out, all_dates[start:n], port[start:n])
