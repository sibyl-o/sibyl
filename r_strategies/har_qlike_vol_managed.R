#!/usr/bin/env Rscript
# Strategy: HAR realized-vol, QLIKE-fit, vol-managed index timer (base R + optim).
#
# Edge: a Corsi HAR (heterogeneous auto-regressive) forecast of next-day realized
# variance from 1d / 5d / 22d RV components, but fit by MINIMIZING the QLIKE loss
# (RV/s2 - log(RV/s2) - 1) rather than OLS — QLIKE is the variance-forecast-proper
# scoring rule (scale-invariant, asymmetrically penalizes under-prediction of vol),
# so the sigma we size on is calibrated for exactly this vol-targeting use. RV is a
# Garman-Klass RANGE estimator (OHLC read straight from parquet), far tighter than
# squared daily returns (which are the fail-safe fallback where OHLC is unusable).
#
# Position_t = sign(mom_{60d,t}) * clip(target_vol / sqrt(RVhat_{t+1}), 0, 3);
# HAR refit every 21d on a rolling window; realized as pos_{t-1} * ret_t (PIT).

# Base R + optim only — no specialist package. optim()/lm() live in the always-
# attached `stats` package; _common.R already loads nanoparquet + jsonlite.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

RV22_LB      <- 22L      # HAR long (monthly) realized-vol lookback
RV5_LB       <- 5L       # HAR medium (weekly) realized-vol lookback
FIT_WINDOW   <- 252L     # rolling window (~1y) of (components -> next-day RV) pairs
REFIT_EVERY  <- 21L      # QLIKE re-fit cadence (optim is not free — refit monthly)
MIN_TRAIN    <- 100L     # min good training pairs before a HAR fit is trusted
MOM_LOOKBACK <- 60L      # trend-direction lookback (sign only)
TARGET_VOL   <- 0.01     # daily target vol (~16% annualized), matches vol-target peers
POS_CAP      <- 3.0      # max leverage from the inverse-vol scaler
RV_FLOOR     <- 1e-8     # variance floor (~0.01% daily vol) so QLIKE's log stays finite

# ---- Index-level Garman-Klass range RV proxy --------------------------------
# For each name, per day: GK = 0.5*(ln H/L)^2 - (2 ln2 - 1)*(ln C/O)^2 (a range
# variance estimator, ~8x more efficient than squared returns). Average across the
# universe -> one index-level daily RV series. PIT (date <= as_of). Reads OHLC
# directly from parquet since rstrat_load_prices returns only (date, close).
build_rv_gk <- function(data_dir, as_of) {
  tickers <- rstrat_universe(data_dir)
  dfs <- list()
  for (t in tickers) {
    path <- file.path(data_dir, paste0(t, ".parquet"))
    if (!file.exists(path)) next
    df <- tryCatch(as.data.frame(read_parquet(path)), error = function(e) NULL)
    if (is.null(df)) next
    if (!all(c("date", "open", "high", "low", "close") %in% names(df))) next
    df$date <- as.Date(df$date)
    if (!is.null(as_of)) df <- df[df$date <= as.Date(as_of), ]
    if (nrow(df) == 0) next
    o <- df$open; h <- df$high; l <- df$low; c <- df$close
    ok <- is.finite(o) & is.finite(h) & is.finite(l) & is.finite(c) &
      o > 0 & h > 0 & l > 0 & c > 0 & h >= l
    if (!any(ok)) next
    hl <- log(h[ok] / l[ok])
    co <- log(c[ok] / o[ok])
    gk <- 0.5 * hl^2 - (2 * log(2) - 1) * co^2
    keep <- is.finite(gk) & gk > 0        # drop degenerate (zero-range) name-days
    if (!any(keep)) next
    dfs[[t]] <- data.frame(date = df$date[ok][keep], gk = gk[keep])
  }
  if (length(dfs) == 0) return(NULL)
  all <- do.call(rbind, dfs)
  all <- all[is.finite(all$gk), ]
  if (nrow(all) == 0) return(NULL)
  agg <- tapply(all$gk, as.character(all$date), mean)
  data.frame(date = as.Date(names(agg)), rv = as.numeric(agg))
}

# ---- QLIKE-minimizing HAR fit ------------------------------------------------
# Fit RV_{t+1} = c + b1*RV_1d + b2*RV_5d + b3*RV_22d minimizing mean QLIKE over the
# training pairs. Warm-start from OLS, then optim (Nelder-Mead). Any parameter set
# that predicts a non-positive variance anywhere on the training set is rejected
# (returns NULL) so the caller skips that fit rather than fabricating a sigma.
fit_har_qlike <- function(x1, x5, x22, y) {
  X <- cbind(x1, x5, x22)
  start <- tryCatch({
    b <- coef(lm(y ~ x1 + x5 + x22))
    b[!is.finite(b)] <- 0
    as.numeric(b)
  }, error = function(e) c(mean(y), 0.3, 0.3, 0.3))
  if (length(start) != 4L || any(!is.finite(start))) {
    start <- c(mean(y), 0.3, 0.3, 0.3)
  }
  obj <- function(theta) {
    s2 <- as.numeric(theta[1] + X %*% theta[2:4])
    if (any(!is.finite(s2)) || any(s2 <= 1e-12)) return(1e12)
    ratio <- y / s2
    if (any(!is.finite(ratio)) || any(ratio <= 0)) return(1e12)
    val <- mean(ratio - log(ratio) - 1)
    if (!is.finite(val)) return(1e12)
    val
  }
  res <- optim(start, obj, method = "Nelder-Mead",
               control = list(maxit = 2000L, reltol = 1e-10))
  theta <- res$par
  if (any(!is.finite(theta))) return(NULL)
  if (obj(theta) >= 1e11) return(NULL)                 # landed in the penalty region
  s2 <- as.numeric(theta[1] + X %*% theta[2:4])
  if (any(!is.finite(s2)) || any(s2 <= 0)) return(NULL)
  theta
}

# ---- Load index return series + aligned RV proxy ----------------------------
idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) ||
    nrow(idx) < (RV22_LB + MIN_TRAIN + MOM_LOOKBACK + 2L)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

rv_gk <- build_rv_gk(opts$data_dir, opts$as_of)
rv <- rep(NA_real_, n)
if (!is.null(rv_gk)) {
  rv <- rv_gk$rv[match(as.character(idx$date), as.character(rv_gk$date))]
}
# Fallback to squared index return wherever the range RV is missing/degenerate,
# then floor so QLIKE's log(RV/s2) stays finite on flat days.
fb <- r^2
need_fb <- !is.finite(rv) | rv <= 0
rv[need_fb] <- fb[need_fb]
rv <- pmax(rv, RV_FLOOR)

# ---- HAR components (all use data through day t inclusive) -------------------
RV1 <- rep(NA_real_, n); RV5 <- rep(NA_real_, n); RV22 <- rep(NA_real_, n)
for (t in seq_len(n)) {
  if (t < RV22_LB) next
  RV1[t]  <- rv[t]
  RV5[t]  <- mean(rv[(t - RV5_LB + 1L):t])
  RV22[t] <- mean(rv[(t - RV22_LB + 1L):t])
}

# ---- Point-in-time position loop --------------------------------------------
# pos[t] uses only data observed by the close of day t: HAR components at t, the
# 60d momentum sign through t, and coefficients fit on training targets rv up to t.
# It is realized against ret[t+1] below (pos_{t-1} * ret_t). No look-ahead.
t0 <- RV22_LB + MIN_TRAIN + 1L
theta <- NULL
pos <- rep(0, n)
for (t in seq_len(n)) {
  if (t < t0 || t <= MOM_LOOKBACK) next

  if (is.null(theta) || ((t - t0) %% REFIT_EVERY == 0L)) {
    k_lo <- max(RV22_LB, t - FIT_WINDOW)
    k_hi <- t - 1L                       # last pair's target is rv[k_hi+1] = rv[t]
    ks <- k_lo:k_hi
    x1 <- RV1[ks]; x5 <- RV5[ks]; x22 <- RV22[ks]; y <- rv[ks + 1L]
    good <- is.finite(x1) & is.finite(x5) & is.finite(x22) & is.finite(y) & y > 0
    if (sum(good) >= MIN_TRAIN) {
      fit <- tryCatch(fit_har_qlike(x1[good], x5[good], x22[good], y[good]),
                      error = function(e) NULL)
      if (!is.null(fit)) theta <- fit
    }
  }
  if (is.null(theta)) next
  if (!is.finite(RV1[t]) || !is.finite(RV5[t]) || !is.finite(RV22[t])) next

  rvhat <- theta[1] + theta[2] * RV1[t] + theta[3] * RV5[t] + theta[4] * RV22[t]
  if (!is.finite(rvhat) || rvhat <= 0) next          # out-of-sample negative -> flat

  vol_hat <- sqrt(rvhat)                             # daily vol forecast for t+1
  # Momentum window ends at t-1 to MATCH garch_vol_target/stochvol_timing —
  # the three sleeves are a same-direction/different-sigma ablation, and a
  # 1-day-fresher window here confounded the vol-model A/B (review 2026-07-18).
  mom <- prod(1 + r[(t - MOM_LOOKBACK):(t - 1L)]) - 1
  scale_pos <- max(min(TARGET_VOL / vol_hat, POS_CAP), 0)
  pos[t] <- sign(mom) * scale_pos
}

# Realize pos_{t-1} * ret_t, emitted from the first active day onward (leading
# warm-up flats are dropped; interspersed 0.0 days after trading begins are kept).
active <- which(pos != 0)
active <- active[active <= (n - 1L)]                 # need a next-day return to realize
if (length(active) == 0L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
js <- min(active):(n - 1L)
port <- pos[js] * r[js + 1L]
rstrat_write_returns(opts$out, idx$date[js + 1L], port)
