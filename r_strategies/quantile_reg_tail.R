#!/usr/bin/env Rscript
# Strategy: cross-sectional conditional-quantile tail alpha (quantreg).
#
# Genuine R edge: quantreg::rq fits the conditional QUANTILE surface, not the
# conditional mean. We pool a rolling cross-section of (trailing OHLCV factors →
# next-day return) and fit rq at tau=0.9 (upside tail) and tau=0.1 (downside
# tail). A name's predicted upper-minus-lower quantile is its tail-asymmetry
# score: names whose factors imply a fat, upside-skewed conditional tail rank
# high. We go long the top decile / short the bottom decile, dollar-neutral and
# gross-normalized — an alpha the OLS/mean-regression path structurally cannot see.
#
# Factors (all as-of t-1): 20d return, Garman-Klass range vol, close-to-VWAP,
# 5d return (reversal). Score_i = q90_hat(x_{i,t-1}) - q10_hat(x_{i,t-1}).
# PIT: rq betas fit on the panel whose targets end at the return realized at t-1
# (features through t-2); scored on t-1 features; realized against day-t returns.

suppressMessages(library(quantreg))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

LOOKBACK_MOM  <- 20L    # trailing-return factor horizon
REV_LOOKBACK  <- 5L     # short-horizon reversal factor horizon
GK_WINDOW     <- 20L    # Garman-Klass range-vol averaging window
TRAIN_WINDOW  <- 120L   # rolling panel of decision-dates feeding each rq fit
REFIT_EVERY   <- 21L    # rq refit cadence (a pooled quantile fit is not cheap)
TAU_HI        <- 0.90   # upside conditional quantile
TAU_LO        <- 0.10   # downside conditional quantile
DECILE        <- 0.10   # long top decile / short bottom decile
MIN_NAMES     <- 20L    # min cross-section width to form a decile book
MIN_TRAIN_OBS <- 250L   # min pooled panel rows before an rq fit is trustworthy
BETA_NAMES    <- c("(Intercept)", "mom20", "gkvol", "c2v", "ret5")

# PIT OHLCV via the shared loader (rstrat_load_prices is close-only), which also
# enforces high >= low — a sanity bar the old private copy lacked (INTENDED
# behavior change, helper consolidation). vwap sits outside rstrat_load_ohlcv's
# OHLCV contract, so it is re-read and joined by date onto the sanity-filtered
# bars; a missing vwap column still skips the name (as before), while per-row
# NA/Inf vwap flows into c2v and drops that obs downstream (also as before).
load_ohlcv <- function(data_dir, ticker, as_of) {
  bars <- rstrat_load_ohlcv(data_dir, ticker, as_of)
  if (is.null(bars)) return(NULL)
  path <- file.path(data_dir, paste0(ticker, ".parquet"))
  raw <- tryCatch(as.data.frame(read_parquet(path)), error = function(e) NULL)
  if (is.null(raw) || !("vwap" %in% names(raw))) return(NULL)
  bars$vwap <- raw$vwap[match(bars$date, as.Date(raw$date))]
  if (nrow(bars) < max(LOOKBACK_MOM, GK_WINDOW) + 2L) return(NULL)
  bars
}

# Per-ticker frame of realized daily return + as-of-date factors.
build_ticker <- function(df) {
  C <- df$close; O <- df$open; H <- df$high; L <- df$low; vw <- df$vwap
  n <- nrow(df)
  ret   <- c(NA, C[-1] / C[-n] - 1)                                            # realized at date[k]
  mom20 <- c(rep(NA, LOOKBACK_MOM), C[(LOOKBACK_MOM + 1):n] / C[1:(n - LOOKBACK_MOM)] - 1)
  ret5  <- c(rep(NA, REV_LOOKBACK), C[(REV_LOOKBACK + 1):n] / C[1:(n - REV_LOOKBACK)] - 1)
  c2v   <- C / vw - 1                                                          # NA/Inf if vwap absent → obs dropped
  gk1   <- rstrat_gk_var(O, H, L, C)                                           # per-day Garman-Klass variance
  gk1[!is.finite(gk1)] <- NA
  gk_roll <- stats::filter(gk1, rep(1 / GK_WINDOW, GK_WINDOW), sides = 1)
  gkvol <- sqrt(pmax(as.numeric(gk_roll), 0))
  data.frame(date = df$date, ret = ret, mom20 = mom20, gkvol = gkvol, c2v = c2v, ret5 = ret5)
}

# Align a per-ticker value column into a [date × ticker] matrix.
to_wide <- function(frames, valcol, all_dates) {
  m <- matrix(NA_real_, length(all_dates), length(frames),
              dimnames = list(as.character(all_dates), names(frames)))
  for (t in names(frames)) {
    d <- frames[[t]]
    m[match(as.character(d$date), rownames(m)), t] <- d[[valcol]]
  }
  m
}

tickers <- rstrat_universe(opts$data_dir)
byt <- list()
for (t in tickers) {
  df <- load_ohlcv(opts$data_dir, t, opts$as_of)
  if (is.null(df)) next
  byt[[t]] <- build_ticker(df)
}

WARMUP <- TRAIN_WINDOW + max(LOOKBACK_MOM, GK_WINDOW) + 3L
all_dates <- if (length(byt)) sort(unique(do.call(c, lapply(byt, function(d) d$date)))) else as.Date(character(0))
if (length(byt) < MIN_NAMES || length(all_dates) < WARMUP + 1L) {
  # Too thin to form a cross-section / fit the panel — a no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

RET <- to_wide(byt, "ret", all_dates)
MOM <- to_wide(byt, "mom20", all_dates)
GK  <- to_wide(byt, "gkvol", all_dates)
C2V <- to_wide(byt, "c2v", all_dates)
RT5 <- to_wide(byt, "ret5", all_dates)

# Fit rq at one tau over the pooled training panel; return finite beta vector or NULL.
fit_beta <- function(train, tau) {
  fit <- tryCatch(
    rq(y ~ mom20 + gkvol + c2v + ret5, tau = tau, data = train, method = "fn"),
    error = function(e) NULL
  )
  if (is.null(fit)) return(NULL)
  cf <- coef(fit)[BETA_NAMES]
  if (length(cf) != length(BETA_NAMES) || any(!is.finite(cf))) return(NULL)
  as.numeric(cf)
}

nd <- length(all_dates)
t0 <- WARMUP + 1L
port <- rep(NA_real_, nd)
beta_hi <- NULL
beta_lo <- NULL

for (t in t0:nd) {
  # Refit the quantile betas on a cadence over the rolling panel ending at t-2
  # (targets = returns realized through t-1). Reuse cached betas between refits.
  if ((t - t0) %% REFIT_EVERY == 0L) {
    d_hi <- t - 2L
    d_lo <- max(d_hi - TRAIN_WINDOW + 1L, 1L)
    if (d_hi >= d_lo) {
      dr <- d_lo:d_hi
      y  <- as.vector(RET[dr + 1L, , drop = FALSE])   # next-day realized return (target date d+1)
      f1 <- as.vector(MOM[dr, , drop = FALSE])
      f2 <- as.vector(GK[dr, , drop = FALSE])
      f3 <- as.vector(C2V[dr, , drop = FALSE])
      f4 <- as.vector(RT5[dr, , drop = FALSE])
      good <- is.finite(y) & is.finite(f1) & is.finite(f2) & is.finite(f3) & is.finite(f4)
      if (sum(good) >= MIN_TRAIN_OBS) {
        train <- data.frame(y = y[good], mom20 = f1[good], gkvol = f2[good],
                            c2v = f3[good], ret5 = f4[good])
        bh <- fit_beta(train, TAU_HI)
        bl <- fit_beta(train, TAU_LO)
        if (!is.null(bh)) beta_hi <- bh
        if (!is.null(bl)) beta_lo <- bl
      }
    }
  }
  if (is.null(beta_hi) || is.null(beta_lo)) next  # no trustworthy model yet

  # Score the t-1 cross-section; realize the resulting book against day-t returns.
  x <- cbind(1, MOM[t - 1L, ], GK[t - 1L, ], C2V[t - 1L, ], RT5[t - 1L, ])
  cur <- RET[t, ]
  pred_hi <- as.numeric(x %*% beta_hi)
  pred_lo <- as.numeric(x %*% beta_lo)
  score <- pred_hi - pred_lo
  ok <- is.finite(score) & is.finite(cur)
  score <- score[ok]; cur <- cur[ok]
  N <- length(score)
  if (N < MIN_NAMES) { port[t] <- 0; next }

  k <- max(1L, floor(N * DECILE))
  ord <- order(score)
  shorts <- head(ord, k)   # lowest tail-asymmetry score
  longs  <- tail(ord, k)   # highest tail-asymmetry score
  half <- 1 / (2 * k)      # dollar-neutral (Σw = 0), gross-normalized (Σ|w| = 1)
  w <- numeric(N)
  w[longs] <- half
  w[shorts] <- -half
  port[t] <- sum(w * cur)
}

rstrat_write_returns(opts$out, all_dates, port)
