#!/usr/bin/env Rscript
# Strategy: correlation-network peripheral tilt (igraph + glasso).
#
# Genuine R edge: on a trailing window we estimate a SPARSE partial-correlation
# network (glasso::glasso on the return-correlation matrix; glasso is REQUIRED —
# fails loudly if absent) and score each name's eigenvector centrality with igraph. We
# take a short-horizon cross-sectional reversal base signal and TILT it INVERSELY
# to centrality — over-weighting peripheral, less-crowded names (which carry a
# lower shared-factor / crowding load) and shrinking the central hubs. Dollar-
# neutral, gross-normalized, rebalanced weekly. Network + signal are formed from
# data through t-1; the resulting book realizes day-t returns (no look-ahead).
#
# Signal:   base_i = -(rev_{i,t-1} - mean)     ; tilt_i = 1/(centrality_i + eps)
#           w_i ∝ base_i · tilt_i  (demeaned → Σw=0, gross-normalized → Σ|w|=1)
# Return:   port_t = Σ_i w_i · r_{i,t}          (held weights vs next-day returns)

suppressMessages(library(igraph))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

# glasso is REQUIRED and fails loudly when absent (CONTRACT rule 1). The earlier
# fail-soft corr-threshold fallback silently substituted a different estimator —
# the tournament would score a "glasso partial-correlation network" series that
# glasso never produced (review finding, 2026-07-18). Missing package => the
# harness skips this strategy's round, never a masquerade.
suppressMessages(library(glasso))

WIN_NET        <- 120L   # trailing window for the network / covariance estimate
REFIT_EVERY    <- 21L    # network refit cadence (glasso is not cheap — monthly)
REBAL_EVERY    <- 5L     # weekly weight rebalance
REV_LOOKBACK   <- 5L     # base reversal signal: prior 1-week cumulative return
MIN_NET_NAMES  <- 10L    # min complete names in the window to estimate a network
MIN_BOOK       <- 5L     # min names to form a cross-sectional book
GLASSO_RHO     <- 0.15   # L1 penalty on the correlation-scale precision matrix
TILT_EPS       <- 0.10   # centrality floor so peripheral names don't blow up
TILT_CAP       <- 5.0    # bound the cross-sectional tilt multiplier (× and 1/×)

# Estimate eigenvector centrality over a trailing return-window matrix.
# win_mat: [days × names], may contain NA. Returns a named centrality vector
# (scaled max=1) over the usable names, or NULL when the network can't be built.
estimate_centrality <- function(win_mat) {
  ok_cols <- colSums(!is.finite(win_mat)) == 0L
  m <- win_mat[, ok_cols, drop = FALSE]
  if (ncol(m) < MIN_NET_NAMES) return(NULL)
  sds <- apply(m, 2, sd)
  m <- m[, is.finite(sds) & sds > 0, drop = FALSE]
  if (ncol(m) < MIN_NET_NAMES) return(NULL)

  adj <- tryCatch({
    # glasso on the CORRELATION matrix (O(1) scale) so RHO is meaningful;
    # partial correlations from the sparse precision give the edge weights.
    C <- cor(m)
    gl <- glasso::glasso(C, rho = GLASSO_RHO, penalize.diagonal = FALSE)
    wi <- gl$wi
    d <- sqrt(pmax(diag(wi), .Machine$double.eps))
    pcor <- -wi / outer(d, d)
    a <- abs(pcor)
    diag(a) <- 0
    a
  }, error = function(e) NULL)
  if (is.null(adj) || !all(is.finite(adj)) || all(adj == 0)) return(NULL)
  adj <- (adj + t(adj)) / 2  # defensive symmetrization for undirected igraph

  g <- tryCatch(
    igraph::graph_from_adjacency_matrix(adj, mode = "undirected",
                                        weighted = TRUE, diag = FALSE),
    error = function(e) NULL
  )
  if (is.null(g)) return(NULL)
  cen <- tryCatch(
    # No explicit weights arg: eigen_centrality defaults to the graph's `weight`
    # edge attribute. (The old `E(g)$weights` — plural — named a NON-existent
    # attribute, silently passing NULL; inert only by accident of that default.)
    igraph::eigen_centrality(g, scale = TRUE)$vector,
    error = function(e) NULL
  )
  if (is.null(cen) || any(!is.finite(cen))) return(NULL)
  names(cen) <- colnames(m)
  cen
}

tickers <- rstrat_universe(opts$data_dir)

# Collect PIT daily returns per ticker → align into a wide [date × ticker] matrix.
rets <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < 2) next
  r <- diff(px$close) / head(px$close, -1)
  rets[[t]] <- data.frame(date = px$date[-1], ret = r)
}
if (length(rets) < MIN_NET_NAMES) {
  # Too thin to form a network cross-section — emit nothing (no-signal, not error).
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

all_dates <- sort(unique(do.call(c, lapply(rets, function(d) d$date))))
mat <- matrix(NA_real_, nrow = length(all_dates), ncol = length(rets),
              dimnames = list(as.character(all_dates), names(rets)))
for (t in names(rets)) {
  d <- rets[[t]]
  mat[match(as.character(d$date), rownames(mat)), t] <- d$ret
}
n <- length(all_dates)

t0 <- WIN_NET + 1L  # first day with a full trailing network window through t-1
if (n < t0 + REBAL_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

port <- rep(NA_real_, n)
centrality <- NULL
w_current <- setNames(rep(0, ncol(mat)), colnames(mat))  # held book weights

for (t in t0:n) {
  # (1) Refit the centrality network on a cadence, from a window ending at t-1.
  if (is.null(centrality) || ((t - t0) %% REFIT_EVERY == 0L)) {
    win <- mat[(t - WIN_NET):(t - 1L), , drop = FALSE]
    cen_new <- estimate_centrality(win)
    if (!is.null(cen_new)) centrality <- cen_new
  }

  # (2) Weekly rebalance: recompute weights from t-1 signal + current centrality.
  if ((t - t0) %% REBAL_EVERY == 0L) {
    w_current[] <- 0  # attempt a fresh book; go flat if we can't form one
    if (!is.null(centrality)) {
      rev_win <- mat[(t - REV_LOOKBACK):(t - 1L), , drop = FALSE]
      cumret <- apply(rev_win, 2, function(x) if (all(is.finite(x))) prod(1 + x) - 1 else NA_real_)
      book <- intersect(names(cumret)[is.finite(cumret)], names(centrality))
      if (length(book) >= MIN_BOOK) {
        base <- cumret[book]
        base <- -(base - mean(base))                 # demeaned reversal (buy losers)
        cen_b <- centrality[book]
        tilt <- 1 / (cen_b + TILT_EPS)               # inverse-centrality tilt
        tilt <- tilt / mean(tilt)
        tilt <- pmin(pmax(tilt, 1 / TILT_CAP), TILT_CAP)
        raw <- base * tilt
        raw <- raw - mean(raw)                        # enforce dollar-neutral (Σw=0)
        gross <- sum(abs(raw))
        if (is.finite(gross) && gross > 0) {
          w_current[book] <- raw / gross              # gross-normalize (Σ|w|=1)
        }
      }
    }
  }

  # (3) Realize day-t return against the currently-held (t-1-derived) weights.
  contrib <- w_current * mat[t, ]
  port[t] <- sum(contrib[is.finite(contrib)])
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])
