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

# Marchenko-Pastur upper support edge for a unit-variance correlation matrix with
# aspect ratio q = n_names / n_obs. RMTstat::qmp(1, ...) is the reference edge; the
# analytic (1+sqrt(q))^2 is the exact bound and a numeric fallback.
mp_upper_edge <- function(n_names, n_obs) {
  edge <- tryCatch(
    RMTstat::qmp(1, ndf = n_obs, pdim = n_names, var = 1),
    error = function(e) NA_real_
  )
  if (!is.finite(edge) || edge <= 0) edge <- (1 + sqrt(n_names / n_obs))^2
  edge
}

tickers <- rstrat_universe(opts$data_dir)

# Collect PIT daily returns per ticker → align into a wide [date × ticker] matrix.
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
mat <- matrix(NA_real_, nrow = length(all_dates), ncol = length(rets),
              dimnames = list(as.character(all_dates), names(rets)))
for (t in names(rets)) {
  d <- rets[[t]]
  mat[match(as.character(d$date), rownames(mat)), t] <- d$ret
}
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
          edge <- mp_upper_edge(Na, W_PCA)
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
      L <- length(X); x0 <- X[-L]; x1 <- X[-1]
      mx0 <- mean(x0); vx0 <- mean((x0 - mx0)^2)
      if (!is.finite(vx0) || vx0 <= 0) next
      b <- mean((x0 - mx0) * (x1 - mean(x1))) / vx0               # AR(1) slope
      if (!is.finite(b) || b <= 0 || b >= 1) next                # need mean reversion
      kappa <- -log(b) * 252
      if (!is.finite(kappa) || kappa < KAPPA_MIN) next           # OU too slow to trust
      a <- mean(x1) - b * mx0
      zeta <- x1 - (a + b * x0)
      var_zeta <- sum(zeta^2) / (length(zeta) - 2L)
      if (!is.finite(var_zeta) || var_zeta <= 0) next
      sigma_eq <- sqrt(var_zeta / (1 - b^2))
      if (!is.finite(sigma_eq) || sigma_eq <= 0) next
      m_ou <- a / (1 - b)
      s[k] <- (X[L] - m_ou) / sigma_eq                           # s-score (dimensionless)
    }
    # Fade the s-score: long negative, short positive; band-gate, dollar-neutralize.
    sig <- -s
    sig[!is.finite(sig)] <- 0
    sig[abs(sig) < ENTRY_S] <- 0
    cur <- mat[i, active_idx]
    trad <- is.finite(cur) & sig != 0
    if (sum(trad) < 2L) 0 else {
      sg <- sig[trad]; sg <- sg - mean(sg)                        # dollar-neutral
      gross <- sum(abs(sg))
      if (gross <= 0) 0 else sum((sg / gross) * cur[trad])        # gross=1, realize vs day-t
    }
  }, error = function(e) NA_real_)

  if (is.finite(day)) port[i] <- day
}

rstrat_write_returns(opts$out, all_dates[first_i:n], port[first_i:n])
