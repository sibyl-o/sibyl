#!/usr/bin/env Rscript
# Strategy: Hurst-regime-switched index timer (pracma).
#
# Genuine R edge: pracma::hurstexp gives the Anis-Lloyd/Peters corrected R/S
# Hurst exponent (Hrs) — a bias-reduced, robust estimator of long-range
# dependence that Python lacks a well-vetted equivalent for. We read the rolling
# Hurst of the index log-close as a regime label and let it FLIP the sign of a
# trailing-move timer: a persistent (trending) tape follows the move, an
# anti-persistent (mean-reverting) tape fades it, and the indeterminate middle
# stays flat.
#
# Regime:   H = Hrs(log-close over past HURST_WINDOW days)   (PIT, through t-1)
# Signal:   H > 0.55 -> pos =  sign(trailing k-day move)      (trend-follow)
#           H < 0.45 -> pos = -sign(trailing k-day move)      (mean-revert)
#           else     -> pos =  0                              (dead-band)
# Return:   port_t = pos_{t-1} · ret_t                        (next-day realized)
#
# NOTE (honest framing): daily-equity Hurst clusters weakly near 0.5 — the
# corrected-R/S estimate rarely leaves the [0.45, 0.55] dead-band decisively and
# is noisy on ~150-day windows, so this is a RESEARCH / EXPERIMENTAL sleeve, not
# an expected-alpha claim. It exists to let the flywheel score the regime idea.

suppressMessages(library(pracma))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

HURST_WINDOW <- 150L  # rolling window for Hurst (>=120d: R/S needs a long series to be stable)
REFIT_EVERY  <- 21L   # Hurst recompute cadence (R/S over multiple scales is not cheap; H is slow-moving)
MOM_LOOKBACK <- 20L   # k-day trailing move whose sign the regime follows/fades
H_TREND      <- 0.55  # H above -> persistent/trending regime
H_MR         <- 0.45  # H below -> anti-persistent/mean-reverting regime; [0.45,0.55] is the dead-band

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < HURST_WINDOW + REFIT_EVERY) {
  # Too little history for a stable rolling Hurst — no signal (not an error).
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
logpx <- log(idx$price)  # log of the cumulative index level = the log-close series
n <- length(r)

pos <- rep(0, n)
H <- NA_real_
for (t in seq_len(n)) {
  if (t <= HURST_WINDOW) next
  # Recompute the Hurst regime on a cadence, on the log-close window through t-1.
  if ((t - HURST_WINDOW - 1L) %% REFIT_EVERY == 0L) {
    win <- logpx[(t - HURST_WINDOW):(t - 1L)]
    he <- tryCatch(suppressWarnings(hurstexp(win, display = FALSE)),
                   error = function(e) NULL)
    H <- if (!is.null(he) && is.finite(he$Hrs)) he$Hrs else NA_real_
  }
  if (!is.finite(H)) next  # skip until a valid Hurst estimate exists
  # Trailing k-day move, through t-1 only (PIT).
  mom <- prod(1 + r[(t - MOM_LOOKBACK):(t - 1L)]) - 1
  s <- sign(mom)
  if (H > H_TREND) {
    pos[t] <- s
  } else if (H < H_MR) {
    pos[t] <- -s
  } else {
    pos[t] <- 0  # indeterminate regime -> stay out
  }
}

# Realize pos_{t-1} against day-t's index return (one-day-lagged, no look-ahead).
port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(HURST_WINDOW + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
