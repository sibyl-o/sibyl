#!/usr/bin/env Rscript
# Strategy: wavelet multiscale trend timer (wavelets — MODWT / la8).
#
# Genuine R edge: the `wavelets` package's MODWT (maximal-overlap DWT, la8
# least-asymmetric filter) is a shift-invariant multiresolution decomposition of
# the index log-price into dyadic scale bands. We reconstruct the *trend* by
# inverting the MODWT after zeroing the sub-8d wavelet details — keeping only the
# mid-scale bands (~8-32d: D4/D5) plus the >32d smooth (S5) — and time the market
# by the SIGN of the reconstructed trend's slope: a denoised multiscale trend
# follower that strips the high-frequency (<8d) chop before reading direction.
#
# Position_{t} = sign(slope of the >=8d trend reconstructed by MODWT over the
# trailing W log-levels through close of day t); realized vs next-day index return.
# PIT: each decomposition sees only the trailing window (data <= t); the periodic
# boundary wraps WITHIN the window (past data), never future — and we read the
# window's LAST reconstructed points, so the signal is causal at the decision edge.

suppressMessages(library(wavelets))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 256L              # rolling window of log-levels (power-of-two; supports a stable 5-level la8 MODWT)
N_LEVELS <- 5L         # decompose to D1(1-2d) .. D5(16-32d) + smooth S5(>32d)
KEEP_FROM <- 4L        # trend band = D4(8-16d)+D5(16-32d)+S5(>32d); zero the sub-8d details D1-D3
RECOMPUTE_EVERY <- 5L  # weekly re-decomposition cadence (MODWT+imodwt isn't free; the >=8d trend is slow)
FILTER <- "la8"        # Daubechies least-asymmetric 8-tap (near-linear phase → clean trend reconstruction)
SLOPE_LOOKBACK <- 10L  # slope of the reconstructed trend over its last ~2 weeks → timing sign

# Reconstruct the >=8d trend from a MODWT of a log-price window: fit the MODWT,
# zero the fine-scale (sub-8d) wavelet detail coefficients W1..W_{KEEP_FROM-1},
# then invert. imodwt is linear, so the reconstruction keeps exactly the retained
# details D_KEEP_FROM..D_J plus the coarsest smooth S_J — a >=8d low-pass trend.
wavelet_trend <- function(x) {
  wt <- modwt(x, filter = FILTER, n.levels = N_LEVELS,
              boundary = "periodic", fast = TRUE)
  for (j in seq_len(KEEP_FROM - 1L)) wt@W[[j]][] <- 0
  as.numeric(imodwt(wt))
}

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + RECOMPUTE_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
logp <- log(idx$price)        # log-level at close of each date (price = cumprod(1+ret) > 0)
n <- length(r)

pos <- rep(0, n)              # pos[t] = position decided at close of day t
sig <- 0                      # held trend sign between weekly recomputes
for (t in seq_len(n)) {
  if (t < W) next
  if ((t - W) %% RECOMPUTE_EVERY == 0L) {
    win <- logp[(t - W + 1L):t]                 # W log-levels ending at close of day t (all dates <= t)
    trend <- tryCatch(wavelet_trend(win), error = function(e) NULL)
    if (!is.null(trend) && length(trend) == W && all(is.finite(trend))) {
      k <- min(SLOPE_LOOKBACK, W)
      seg <- tail(trend, k)                     # read the LAST reconstructed points (the decision edge)
      slope <- tryCatch(coef(lm(seg ~ seq_len(k)))[2L], error = function(e) NA_real_)
      sig <- if (is.finite(slope)) sign(slope) else 0
    } else {
      sig <- 0                                  # decomposition failed → flat; never fabricate a value
    }
  }
  pos[t] <- sig
}

# Position decided at close of day t earns day t+1's return (pos[t-1]*ret[t]) — PIT, no look-ahead.
port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
