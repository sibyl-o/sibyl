#!/usr/bin/env Rscript
# Strategy: PCA residual reversal — Avellaneda-Lee statistical arbitrage (RMTstat).
#
# Genuine R edge: RMTstat gives the Marchenko-Pastur upper edge, so we keep ONLY
# the correlation eigenvalues that stand above the random-matrix noise bulk as
# real risk factors (a principled cutoff, not a hand-picked "top 15"). Each name
# is regressed on those eigenportfolios; the cumulative regression residual is a
# mean-reverting OU process whose z-score (s-score) prices the idiosyncratic
# dislocation. We fade it: long very-negative s (cheap vs factors), short very-
# positive s (rich vs factors), dollar-neutral, gross-normalized to 1.
#
# Factors+betas are fit on the trailing window ending t-1; the s-score reads the
# residual through t-1; the book is realized against day-t returns (no peeking).

# Hard dependency, loaded loudly on purpose: rstrat_mp_edge (in _common.R) falls
# back to the analytic (1+sqrt(q))^2 edge when RMTstat is absent, but this
# strategy's premise is the reference qmp() edge — a missing package should fail
# the run here, not silently degrade.
suppressMessages(library(RMTstat))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W_PCA       <- 252L                 # eigenportfolio estimation window (~1y, Avellaneda-Lee)
L_REG       <- 60L                  # factor-regression / OU residual window (~1 quarter)
REFIT_EVERY <- 21L                  # refit the (expensive) eigen basis monthly; s-scores daily
MAX_FACTORS <- 15L                  # cap retained factors (AL keep ~15 systematic risk modes)
MIN_NAMES   <- 20L                  # need a cross-section for a stable correlation eigenbasis
ENTRY_S     <- 1.25                 # AL open-trade s-score band — only trade real dislocations
KAPPA_MIN   <- 252 / (L_REG / 2)    # require reversion time << window ⇒ trustworthy OU fit

# PIT daily-returns panel, union-aligned. Rows are dated at the return's
# REALIZATION date — the same convention the old hand-rolled matrix used
# (ret realized on date t sits in row t), so all window ([i-W, i-1]) and
# realize-vs-day-t (row i) indexing below is unchanged. Halt-gap guarded:
# returns spanning > GAP_MAX_CAL_DAYS calendar days are dropped (NA cells),
# which the complete-column filters below already handle.
panel <- rstrat_panel(opts$data_dir, opts$as_of, value = "ret",
                      align = "union", min_names = MIN_NAMES)
if (is.null(panel)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat
n <- length(all_dates)

first_i <- W_PCA + 1L
if (n < first_i) {
  # Not enough history to form even one factor window — no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

port      <- rep(0, n)     # flat until we have a factor basis + a live s-score
active_idx <- NULL         # columns of `mat` in the current eigenportfolio basis
Qc        <- NULL          # cached eigenportfolio weights (Na × m), = eigvec / sd

for (i in first_i:n) {
  # --- (Re)fit the eigenportfolios on a cadence, using ONLY rows through i-1. ---
  if ((i - first_i) %% REFIT_EVERY == 0L) {
    active_idx <- NULL; Qc <- NULL
    fit <- tryCatch({
      Rwin <- mat[(i - W_PCA):(i - 1L), , drop = FALSE]          # [W_PCA × N]
      good <- apply(Rwin, 2, function(c) all(is.finite(c)))       # complete columns
      if (sum(good) >= MIN_NAMES) {
        act <- which(good)
        Rw  <- Rwin[, act, drop = FALSE]
        sdv <- apply(Rw, 2, sd)
        keep <- is.finite(sdv) & sdv > 0
        act <- act[keep]; Rw <- Rw[, keep, drop = FALSE]; sdv <- sdv[keep]
        Na <- length(act)
        if (Na >= MIN_NAMES) {
          C  <- cor(Rw)
          eg <- eigen(C, symmetric = TRUE)
          edge <- rstrat_mp_edge(Na, W_PCA)
          m <- min(sum(eg$values > edge), MAX_FACTORS, Na - 1L)
          if (m >= 1L) {
            V <- eg$vectors[, seq_len(m), drop = FALSE]           # [Na × m]
            list(act = act, Q = V / sdv)                          # eigenportfolio weights
          } else NULL
        } else NULL
      } else NULL
    }, error = function(e) NULL)
    if (!is.null(fit)) { active_idx <- fit$act; Qc <- fit$Q }
  }
  if (is.null(Qc)) next  # no usable factor basis this cadence → flat day (0.0)

  # --- Daily: regress each name on the cached eigenportfolios over [i-L_REG, i-1]. ---
  day <- tryCatch({
    reg <- mat[(i - L_REG):(i - 1L), active_idx, drop = FALSE]    # [L_REG × Na]
    Gz  <- reg; Gz[!is.finite(Gz)] <- 0                           # zero-fill for factor build
    Fmat <- Gz %*% Qc                                             # eigenportfolio returns [L_REG × m]
    D <- cbind(1, Fmat)
    resid <- qr.resid(qr(D), Gz)                                  # OLS residuals, all names at once
    Na <- length(active_idx)
    s <- rep(NA_real_, Na)
    colfin <- apply(reg, 2, function(c) all(is.finite(c)))
    for (k in which(colfin)) {
      rk <- resid[, k]
      if (any(!is.finite(rk))) next
      X <- cumsum(rk)                                             # auxiliary OU process
      fit_ou <- rstrat_fit_ar1(X)   # moment AR(1)/OU fit (extracted from this file); NULL unless 0<b<1
      if (is.null(fit_ou)) next                                   # no trustworthy mean reversion
      if (fit_ou$kappa_ann < KAPPA_MIN) next                      # OU too slow to trust
      s[k] <- (X[length(X)] - fit_ou$mu) / fit_ou$sigma_eq        # s-score (dimensionless)
    }
    # Fade the s-score: long negative, short positive; band-gate, dollar-neutralize.
    sig <- -s
    sig[!is.finite(sig)] <- 0
    sig[abs(sig) < ENTRY_S] <- 0
    cur <- mat[i, active_idx]
    trad <- is.finite(cur) & sig != 0                             # band-gated + day-t return exists
    w <- rstrat_neutralize_weights(sig[trad])                     # dollar-neutral, gross=1 (NULL when <2 names)
    if (is.null(w)) 0 else sum(w * cur[trad])                     # realize vs day-t
  }, error = function(e) NA_real_)

  if (is.finite(day)) port[i] <- day
}

rstrat_write_returns(opts$out, all_dates[first_i:n], port[first_i:n])
