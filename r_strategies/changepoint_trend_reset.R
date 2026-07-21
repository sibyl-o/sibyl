#!/usr/bin/env Rscript
# Strategy: change-point trend reset (changepoint).
#
# Genuine R edge: changepoint::cpt.meanvar (PELT method, MBIC penalty) does a
# pruned EXACT segmentation of the index return series into mean+variance-
# homogeneous regimes — it recovers true break locations that Python's
# ruptures/heuristic detectors only approximate. On a fresh structural break we
# RESET the momentum lookback to the post-break segment (so a newborn trend is
# not diluted by stale pre-break data) and take exposure = sign(post-break
# drift). If that same break is ALSO a variance up-shift (turbulent regime) we
# scale exposure down. Absent a recent break it is a plain fixed-lookback TSMOM
# timer on the index.
#
# Position_t = sign(post-break drift through t-1) * vol_scale;
# realized against next-day index return (pos[t-1] * ret[t]).

suppressMessages(library(changepoint))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 500L              # rolling window for the PELT change-point search
REFIT_EVERY <- 21L     # re-detect cadence (~monthly; PELT on 500 pts isn't free)
MOM_LOOKBACK <- 60L    # default drift lookback when no recent structural break
MINSEG <- 10L          # cpt.meanvar minseglen + floor for a trustworthy reset
RECENT_MAX <- 120L     # a break is "recent" only if its post-break run <= this
VOL_SHIFT_RATIO <- 1.5 # post/pre segment variance ratio flagging a vol up-shift
VOL_SCALE <- 0.5       # exposure multiplier under a flagged vol regime shift

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

pos <- rep(0, n)
reset_active <- FALSE     # TRUE when a recent break anchors the drift window
break_pos <- NA_integer_  # global index of the last PRE-break observation
vol_scale <- 1.0
ready <- FALSE            # set once the first detection has succeeded

for (t in seq_len(n)) {
  if (t <= W) next
  # Re-detect on a cadence, using ONLY returns through t-1 (point-in-time).
  if ((t - W - 1L) %% REFIT_EVERY == 0L) {
    win <- r[(t - W):(t - 1L)]  # win[j] == r[(t-W)+j-1]; win[W] == r[t-1]
    cp <- tryCatch(
      cpt.meanvar(win, method = "PELT", penalty = "MBIC", minseglen = MINSEG),
      error = function(e) NULL
    )
    reset_active <- FALSE
    vol_scale <- 1.0
    if (!is.null(cp)) {
      ready <- TRUE
      cps <- tryCatch(cpts(cp), error = function(e) integer(0))
      if (length(cps) >= 1L) {
        last_cp <- max(cps)              # local index of last pre-break obs
        post_len <- W - last_cp          # post-break obs inside the window
        if (post_len >= MINSEG && post_len <= RECENT_MAX) {
          # Recent, trustworthy break: anchor the drift to post-break data.
          reset_active <- TRUE
          break_pos <- (t - W) + last_cp - 1L  # global last pre-break index
          pe <- tryCatch(param.est(cp), error = function(e) NULL)
          if (!is.null(pe) && !is.null(pe$variance)) {
            vv <- pe$variance
            m <- length(vv)
            if (m >= 2L && is.finite(vv[m]) && is.finite(vv[m - 1L]) &&
                vv[m - 1L] > 0 && vv[m] / vv[m - 1L] > VOL_SHIFT_RATIO) {
              vol_scale <- VOL_SCALE     # variance up-shift → cut exposure
            }
          }
        }
      }
    }
  }
  if (!ready) next
  # Drift window: accumulating post-break data if a recent break reset us,
  # else a rolling fixed lookback. Both use only returns through t-1.
  start <- if (reset_active) break_pos + 1L else (t - 1L) - MOM_LOOKBACK + 1L
  if (!is.finite(start) || start < 1L || start > (t - 1L)) next
  mom <- prod(1 + r[start:(t - 1L)]) - 1
  if (!is.finite(mom)) next
  pos[t] <- sign(mom) * vol_scale
}

# Realize each position against the NEXT day's return: pos[t-1] * ret[t].
port <- pos[seq_len(n - 1L)] * r[2:n]
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
