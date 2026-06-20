#!/usr/bin/env Rscript
# Strategy: state-space local-linear-trend following (KFAS).
#
# Genuine R edge: KFAS implements the exact diffuse Kalman filter/smoother for
# Gaussian state-space models — the canonical way to extract a latent TREND
# (level + velocity) from a noisy price with proper uncertainty handling, far
# beyond a fixed-window moving average. Python's statsmodels UnobservedComponents
# is the closest analog but KFAS's multivariate/diffuse handling is more mature.
#
# Fit a local-linear-trend (level + slope) to log market price, run the CAUSAL
# Kalman FILTER (not the smoother), and go long when the filtered slope is up.
# Position_{t} = sign(filtered_slope_{t-1}); realized against next-day return.

suppressMessages(library(KFAS))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

TRAIN <- 252L  # initial window to estimate the two state variances (hyperparams)

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < TRAIN + 21L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
y <- log(idx$price)
n <- length(y)

# Local linear trend: level + slope, both with their own process variance, plus
# observation noise. Estimate the three variances by ML on the initial window
# (hyperparams only — the filtered STATES below remain causal/PIT).
build <- function(series) {
  SSModel(series ~ SSMtrend(degree = 2, Q = list(matrix(NA), matrix(NA))), H = matrix(NA))
}
fit <- tryCatch(
  fitSSM(build(y[seq_len(TRAIN)]), inits = c(-7, -7, -7), method = "BFGS"),
  error = function(e) NULL
)
if (is.null(fit)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# Apply the fitted variances to the full series and run the (causal) filter.
model <- build(y)
model$Q <- fit$model$Q
model$H <- fit$model$H
kf <- tryCatch(KFS(model, filtering = "state", smoothing = "none"),
               error = function(e) NULL)
if (is.null(kf)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

# att = filtered state E[alpha_t | y_1..t]; column 2 is the slope (velocity).
slope <- kf$att[, 2]
pos <- ifelse(is.finite(slope) & slope > 0, 1, 0)  # long when trend velocity > 0

# Realized: yesterday's filtered-slope sign times today's index return.
r <- idx$ret
port <- pos[seq_len(n - 1L)] * r[2:n]
keep <- seq.int(TRAIN + 1L, n - 1L)  # only trade after the hyperparams are estimated
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
