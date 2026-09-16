#!/usr/bin/env Rscript
# Strategy: copula-based statistical-arbitrage pairs (copula).
#
# Genuine R edge: the `copula` package fits a real bivariate dependence structure
# (Clayton / Gumbel / normal / t, AIC-selected on rank pseudo-observations) to the
# most co-moving name pairs — not the linear-spread z-score most pairs bots use.
# The conditional "mispricing index" MI = P(U<=u | V=v) - 0.5 (the copula
# h-function) measures how over/under-valued X is GIVEN Y's move, capturing the
# tail-asymmetric divergence a Gaussian spread misses.
#
# Signal:   per pair cumulate C_t = Σ (MI_s); short-spread when C>=+D, long-spread
#           when C<=-D, unwind when C reverts through 0. Spread = X - Y.
# Sizing:   equal-weight the active (positioned) pairs, gross-normalized (Σ|w|=1).
# PIT:      pair selection + marginals + copulas fit on the window ending t-1
#           (refit monthly, fresh each block); the position held on day t uses the
#           cumulative MI only through t-1, realized against the day-t return.

suppressMessages(library(copula))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

# Parallel-safe, run-reproducible RNG. fitCopula(mpl) is deterministic (moment
# start + optim, no random restarts), but pin the stream kind so mclapply's
# per-fork seeding (mc.set.seed=TRUE by default) is bit-reproducible across runs.
RNGkind("L'Ecuyer-CMRG")
set.seed(20260718L)

W              <- 252L   # trailing window for pair selection + copula/marginal fit (~1y)
REFIT_EVERY    <- 21L    # monthly refit cadence — fitCopula is not cheap
N_PAIRS        <- 15L    # keep the top ~10-20 co-moving pairs (disjoint tickers)
MIN_CORR       <- 0.5    # only pair genuinely co-moving names (stationary spread)
OPEN_THRESHOLD <- 1.0    # cumulative-MI breach to open (~1 block-end sigma of Σ MI)
EPS            <- 1e-4   # clamp marginal CDF off {0,1} so the h-function stays finite

# ---- helpers ----------------------------------------------------------------

# Fit the best bivariate copula (by AIC) over normal/t/Clayton/Gumbel on the rank
# pseudo-observations of two return series. Returns a fitted copula object (with
# parameters filled) or NULL if every family fails to fit.
fit_pair_copula <- function(rx, ry) {
  u <- tryCatch(pobs(cbind(rx, ry)), error = function(e) NULL)
  if (is.null(u)) return(NULL)
  fams <- list(normalCopula(dim = 2L), tCopula(dim = 2L),
               claytonCopula(dim = 2L), gumbelCopula(dim = 2L))
  best <- NULL
  best_aic <- Inf
  for (cop0 in fams) {
    fit <- suppressWarnings(tryCatch(
      fitCopula(cop0, u, method = "mpl", estimate.variance = FALSE),
      error = function(e) NULL))
    if (is.null(fit)) next
    ll <- tryCatch(as.numeric(logLik(fit)), error = function(e) NA_real_)
    if (!is.finite(ll)) ll <- tryCatch(fit@loglik, error = function(e) NA_real_)
    if (!is.finite(ll)) next
    aic <- -2 * ll + 2 * length(fit@estimate)
    if (is.finite(aic) && aic < best_aic) {
      best_aic <- aic
      best <- fit@copula
    }
  }
  best
}

# Conditional mispricing h-function P(U<=u | V=v) - 0.5 for an exchangeable
# bivariate copula (all four families are symmetric, so the conditioning order is
# moot). NA on any numerical failure so the caller can skip that day.
mispricing <- function(cop, u, v) {
  h <- tryCatch(cCopula(matrix(c(v, u), nrow = 1L), copula = cop)[1L, 2L],
                error = function(e) NA_real_)
  if (!is.finite(h)) return(NA_real_)
  h - 0.5
}

clamp01 <- function(p) min(max(p, EPS), 1 - EPS)

# Select up to N_PAIRS disjoint, positively-co-moving pairs on the window and fit
# each pair's copula + empirical marginals. Returns a list of pair-state records
# (x/y = original matrix column indices, C = cumulative MI, pos in {-1,0,1}).
build_active <- function(mat, win_rows) {
  sub <- mat[win_rows, , drop = FALSE]
  complete <- which(apply(sub, 2L, function(col) all(is.finite(col))))
  if (length(complete) < 2L) return(list())
  subc <- sub[, complete, drop = FALSE]
  cm <- suppressWarnings(cor(subc))
  ut <- which(upper.tri(cm))
  if (length(ut) == 0L) return(list())
  cij <- cm[ut]
  ra <- row(cm)[ut]
  ca <- col(cm)[ut]
  keep <- is.finite(cij) & cij >= MIN_CORR
  if (!any(keep)) return(list())
  ra <- ra[keep]; ca <- ca[keep]; cij <- cij[keep]
  ord <- order(cij, decreasing = TRUE)
  # (1) CANDIDATE POOL: the top-M correlation-ranked pairs — NOT disjoint yet, and
  #     NOT filtered on fit success yet. Bounded so we fit a manageable superset.
  M <- min(length(ord), N_PAIRS * 5L)   # e.g. 75 candidates for N_PAIRS=15
  cand <- lapply(ord[seq_len(M)], function(k) c(a = ra[k], b = ca[k], corr = cij[k]))

  # (2) FIT the whole candidate pool IN PARALLEL — the entire cost is here (4-family
  #     MPL fits per pair, independent). fork()+COW means each worker reads subc
  #     without copying it; only the small result (S4 copula + two 1-column ecdf
  #     closures) serializes back. mclapply preserves input order → results stay
  #     correlation-ranked. A pair whose 4 families all fail returns NULL.
  fitted <- parallel::mclapply(cand, function(abk) {
    a <- as.integer(abk[1L]); b <- as.integer(abk[2L])
    cop <- fit_pair_copula(subc[, a], subc[, b])
    if (is.null(cop)) return(NULL)
    list(a = a, b = b, x = complete[a], y = complete[b], cop = cop,
         Fx = ecdf(subc[, a]), Fy = ecdf(subc[, b]), C = 0.0, pos = 0L)
  }, mc.cores = rstrat_cores())
  fitted <- Filter(function(z) is.list(z) && !is.null(z$cop), fitted)
  if (length(fitted) == 0L) return(list())

  # (3) GREEDY DISJOINT SELECT the top N_PAIRS by correlation from the SUCCESSFUL
  #     fits. Disjointness applies AFTER fit success, so a failed high-corr pair
  #     never blocks a lower-corr pair sharing its tickers. NOTE the candidate
  #     pool is still capped at the top-M ranked pairs: in a hub-dominated
  #     correlation regime (top-M pairs chained through few tickers) the book can
  #     fill below N_PAIRS even though fittable disjoint pairs exist past rank M —
  #     a deliberate cost cap, not "fill until N succeed" (review note 2026-07-18).
  used <- logical(ncol(subc))
  active <- list()
  for (f in fitted) {
    if (length(active) >= N_PAIRS) break
    if (used[f$a] || used[f$b]) next
    used[f$a] <- TRUE; used[f$b] <- TRUE
    active[[length(active) + 1L]] <- f[c("x", "y", "cop", "Fx", "Fy", "C", "pos")]
  }
  active
}

# ---- load PIT returns → wide [date × ticker] matrix -------------------------

# rstrat_panel rows are dated at the return's REALIZATION date — the same
# convention the hand-rolled diff(close) matrix here used (rows at px$date[-1]),
# so all downstream indexing (win_rows ending t-1, day-t realization) is
# unchanged. Returns spanning > GAP_MAX_CAL_DAYS calendar days are now dropped
# by the shared loader (intended halt-gap guard).
panel <- rstrat_panel(opts$data_dir, opts$as_of, value = "ret",
                      align = "union", min_names = 4L)
if (is.null(panel)) {
  # Too few names to form pairs — a no-signal result, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat
n <- length(all_dates)
if (n < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# ---- walk forward: refit monthly, trade each pair's mispricing flag ---------

first_refit <- W + 1L
port <- numeric(n)   # 0.0 for warmup / flat days; the helper drops NA/Inf
active <- list()

for (t in seq_len(n)) {
  # (A) monthly PIT refit on the window ending t-1 (fresh state each block, which
  #     also bounds any marginal-ecdf drift in the cumulative flag).
  if (t >= first_refit && (t - first_refit) %% REFIT_EVERY == 0L) {
    active <- build_active(mat, (t - W):(t - 1L))
  }
  if (length(active) == 0L) next

  # (B) realize day-t return using positions decided from data through t-1.
  day_ret <- 0.0
  wsum <- 0L
  for (k in seq_along(active)) {
    p <- active[[k]]
    if (p$pos == 0L) next
    rx <- mat[t, p$x]; ry <- mat[t, p$y]
    if (!is.finite(rx) || !is.finite(ry)) next
    day_ret <- day_ret + p$pos * (rx - ry)
    wsum <- wsum + 1L
  }
  # Each active spread has two unit legs, so divide by 2 * pair count to keep
  # total absolute leg exposure at one. OPEN: wsum includes only pairs whose
  # two returns are finite on day t; resolving that same-day missing-return
  # denominator/executability issue requires a separate position-state design.
  if (wsum > 0L) port[t] <- day_ret / (2.0 * wsum)   # gross-normalized: Σ|w| = 1

  # (C) update each pair's cumulative mispricing + state using day-t returns
  #     (now information through t → drives the position held on t+1).
  for (k in seq_along(active)) {
    p <- active[[k]]
    rx <- mat[t, p$x]; ry <- mat[t, p$y]
    if (!is.finite(rx) || !is.finite(ry)) next
    mi <- mispricing(p$cop, clamp01(p$Fx(rx)), clamp01(p$Fy(ry)))
    if (!is.finite(mi)) next
    C <- p$C + mi
    pos <- p$pos
    if (pos == 0L) {
      if (C >= OPEN_THRESHOLD) pos <- -1L        # X persistently over-valued → short spread
      else if (C <= -OPEN_THRESHOLD) pos <- 1L   # X persistently under-valued → long spread
    } else if (pos == -1L && C <= 0.0) {
      pos <- 0L                                  # reverted → unwind
    } else if (pos == 1L && C >= 0.0) {
      pos <- 0L
    }
    active[[k]]$C <- C
    active[[k]]$pos <- pos
  }
}

if (!any(port != 0.0)) {
  # Never breached a threshold — a genuine no-signal result, emit nothing.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
# Emit only from the first possible refit day: the >=W-day prefix before any
# copula could be fit is not decided-flat, and padding the series with 0.0 rows
# inflated the scored sample vs siblings that slice (review finding, 2026-07-18).
rstrat_write_returns(opts$out, all_dates[first_refit:n], port[first_refit:n])
