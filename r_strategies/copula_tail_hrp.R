#!/usr/bin/env Rscript
# Strategy: copula lower-tail-dependence HRP (copula).
#
# Genuine R edge: the `copula` package estimates the pairwise LOWER tail-dependence
# lambda_L — the probability two names crash together in the joint left tail — the
# co-crash structure ordinary Pearson covariance is blind to. We cluster names on a
# tail-dependence distance d_ij = sqrt(0.5*(1 - lambda_L)) (co-crashing names sit in
# one cluster), then run Lopez de Prado Hierarchical Risk Parity (quasi-diagonalize
# via hclust + recursive bisection, inverse-variance within clusters) for long-only
# weights that spread risk ACROSS tail-clusters. A ~monthly risk-overlay sleeve.
#
# Weights at rebalance date d use returns through d; realized as w_{d} . r_t for the
# days t > d until the next rebalance (PIT — the weight for day t never sees day t).

suppressMessages(library(copula))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L             # trailing window for tail-dependence + covariance (~1y; tails need a big sample)
REBAL_EVERY <- 21L    # ~monthly rebalance — ALSO the copula tail-dep refit cadence (the expensive step)
MIN_NAMES <- 8L       # need a real cross-section to cluster tail structure
MAX_NAMES <- 40L      # cap the O(N^2) pairwise tail-dep estimation per refit (deterministic, PIT-clean)
TAIL_METHOD <- "Schmid.Schmidt"  # nonparametric lower-tail-dep estimator in copula::fitLambda
LINKAGE <- "single"   # Lopez de Prado's HRP uses single-linkage for quasi-diagonalization

# --- HRP primitives (Lopez de Prado 2016) -----------------------------------

# Inverse-variance cluster variance: variance of the min-variance-ish IVP portfolio
# over the sub-covariance of one cluster (positions = original column indices).
getClusterVar <- function(cov, ci) {
  sub <- cov[ci, ci, drop = FALSE]
  ivp <- 1 / pmax(diag(sub), 1e-12)   # floor variance so a flat name can't blow up 1/var
  ivp <- ivp / sum(ivp)
  as.numeric(t(ivp) %*% sub %*% ivp)
}

# Recursive bisection over the quasi-diagonal order `sortIx` (a permutation of the
# column positions). Returns long-only weights (>=0, sum 1), indexed by column position.
getRecBipart <- function(cov, sortIx) {
  w <- rep(1, ncol(cov))
  cItems <- list(sortIx)
  while (length(cItems) > 0) {
    newItems <- list()
    for (ci in cItems) {
      if (length(ci) > 1) {
        half <- length(ci) %/% 2L
        newItems[[length(newItems) + 1L]] <- ci[seq_len(half)]
        newItems[[length(newItems) + 1L]] <- ci[(half + 1L):length(ci)]
      }
    }
    cItems <- newItems
    if (length(cItems) == 0) break
    for (i in seq(1L, length(cItems), by = 2L)) {   # cItems has even length (2 halves per parent)
      c0 <- cItems[[i]]
      c1 <- cItems[[i + 1L]]
      v0 <- getClusterVar(cov, c0)
      v1 <- getClusterVar(cov, c1)
      denom <- v0 + v1
      alpha <- if (is.finite(denom) && denom > 0) 1 - v0 / denom else 0.5
      w[c0] <- w[c0] * alpha
      w[c1] <- w[c1] * (1 - alpha)
    }
  }
  w
}

# --- copula lower-tail-dependence -> HRP weights ----------------------------

# Pairwise lower tail-dependence matrix from a clean (no-NA) window of returns,
# via the copula package's nonparametric estimator. Loud failure if copula is
# broken; the CALLER wraps this in tryCatch and skips the rebalance on error.
tail_dep_lambda <- function(R) {
  u <- copula::pobs(R)                                  # pseudo-observations (rank scores in (0,1))
  Lam <- copula::fitLambda(u, method = TAIL_METHOD, lower.tail = TRUE)
  if (is.list(Lam) && !is.null(Lam$Lambda)) Lam <- Lam$Lambda  # method "t" returns a list; be defensive
  Lam <- as.matrix(Lam)
  Lam[!is.finite(Lam)] <- 0
  Lam <- pmin(pmax(Lam, 0), 1)
  Lam <- (Lam + t(Lam)) / 2                             # enforce symmetry
  diag(Lam) <- 1
  Lam
}

# Full pipeline: clean window R (n x d, no NAs) -> named long-only HRP weights.
hrp_tail_weights <- function(R) {
  Lam <- tail_dep_lambda(R)
  D <- sqrt(0.5 * (1 - Lam))          # tail-dependence distance: 0 = always crash together, ~0.707 = independent
  diag(D) <- 0
  hc <- hclust(as.dist(D), method = LINKAGE)
  sortIx <- hc$order                  # quasi-diagonalization leaf order (column positions)
  w <- getRecBipart(cov(R), sortIx)
  names(w) <- colnames(R)
  w / sum(w)
}

# --- assemble the PIT wide returns matrix -----------------------------------

tickers <- rstrat_universe(opts$data_dir)
rets <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < 2) next
  rets[[t]] <- data.frame(date = px$date[-1], ret = diff(px$close) / head(px$close, -1))
}
if (length(rets) < MIN_NAMES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

all_dates <- sort(unique(do.call(c, lapply(rets, function(d) d$date))))
mat <- matrix(NA_real_, length(all_dates), length(rets),
              dimnames = list(as.character(all_dates), names(rets)))
for (t in names(rets)) {
  d <- rets[[t]]
  mat[match(as.character(d$date), rownames(mat)), t] <- d$ret
}
n <- length(all_dates)
if (n < W + 1L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# --- backtest: realize with held weights, then rebalance (weights take effect next day) ---

port <- rep(NA_real_, n)
w_active <- NULL   # named weights currently held, over a subset of tickers

for (i in seq_len(n)) {
  # (1) realize day-i return with the weights set at the most recent PRIOR rebalance.
  if (!is.null(w_active)) {
    nm <- names(w_active)
    r_i <- mat[i, nm]
    ok <- is.finite(r_i)
    if (any(ok)) {
      wv <- w_active[ok]
      s <- sum(wv)
      if (s > 0) port[i] <- sum((wv / s) * r_i[ok])   # renormalize over names present today (stay invested)
    }
  }
  # (2) rebalance AFTER realizing -> the new weights only touch days > i (no look-ahead).
  if (i >= W && ((i - W) %% REBAL_EVERY == 0L)) {
    win <- mat[(i - W + 1L):i, , drop = FALSE]
    complete <- colnames(win)[colSums(!is.finite(win)) == 0L]   # only full-history names in the window
    if (length(complete) >= MIN_NAMES) {
      if (length(complete) > MAX_NAMES) complete <- sort(complete)[seq_len(MAX_NAMES)]
      R <- win[, complete, drop = FALSE]
      neww <- tryCatch(hrp_tail_weights(R), error = function(e) NULL)   # SKIP this rebalance on any fit error
      if (!is.null(neww) && all(is.finite(neww)) && abs(sum(neww) - 1) < 1e-6) {
        w_active <- neww
      }
    }
  }
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])
