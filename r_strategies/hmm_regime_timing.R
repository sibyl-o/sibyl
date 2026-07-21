#!/usr/bin/env Rscript
# Strategy: HMM regime-timing on the equal-weight index (HiddenMarkov).
#
# Genuine R edge: HiddenMarkov fits a discrete Gaussian hidden-Markov model by
# Baum-Welch (EM) and exposes the FORWARD (filtered) variable — a proper
# regime-switching vol timer that Python's hmmlearn matches only awkwardly on the
# filtered (not smoothed) path. We fit a 2-state Gaussian HMM on the index's daily
# returns, LABEL the states by conditional variance (low-vol vs high-vol) so
# identity is stable across refits despite EM label-switching, and set next-day
# exposure to the filtered P(low-vol regime) — risk-on in calm states, risk-off in
# turbulent. (depmixS4 was the original engine; it was archived off CRAN, so this
# uses HiddenMarkov's dthmm/BaumWelch/forwardback — same filtered-posterior math.)
#
# Exposure_k = P(low-vol | returns THROUGH day k)  ∈ [0, 1]  (filtered, frozen params)
# Return     = pos[t-1] · ret[t]                   (formed at close t-1, earns day t)

suppressMessages(library(HiddenMarkov))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

N_STATES    <- 2L    # low-vol / high-vol regimes — the robust risk-on/off dichotomy (2-3 allowed)
W           <- 252L  # rolling window per HMM fit (~1y of daily returns)
REFIT_EVERY <- 21L   # EM re-fit cadence (BaumWelch is not cheap; ~monthly)
EM_MAXIT    <- 400L  # EM iteration cap per fit
SEP_MIN     <- 1.10  # min high/low conditional-sd ratio to (re)lock: an ambiguous
                     # (poorly-separated) refit KEEPS the previous lock rather than
                     # risk a which.min() label flip that would invert exposure ~21d

idx <- rstrat_market_index(opts$data_dir, opts$as_of)
if (is.null(idx) || nrow(idx) < W + REFIT_EVERY) {
  # Too little index history to fit a regime model — no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
r <- idx$ret
n <- length(r)

# Fixed, variance-separated starting params so BaumWelch is DETERMINISTIC across
# refits (no random restarts): equal means, sds fanned low→high, persistent Pi.
init_params <- function(win) {
  s <- stats::sd(win); if (!is.finite(s) || s <= 0) s <- 0.01
  list(
    Pi    = 0.90 * diag(N_STATES) + (0.10 / (N_STATES - 1)) * (1 - diag(N_STATES)),
    delta = rep(1 / N_STATES, N_STATES),
    pm    = list(mean = rep(mean(win), N_STATES),
                 sd   = s * seq(0.6, 1.8, length.out = N_STATES))
  )
}

# Fit a K-state Gaussian HMM on one window (errors propagate to the caller's tryCatch).
fit_hmm <- function(win) {
  ip <- init_params(win)
  obj <- dthmm(win, ip$Pi, ip$delta, "norm", ip$pm)
  BaumWelch(obj, control = bwcontrol(maxiter = EM_MAXIT, tol = 1e-5, prt = FALSE))
}

# Filtered P(low-vol) at the LAST obs of `win`, under frozen params. HiddenMarkov's
# logalpha[t, ] is the (log) forward variable P(S_t, y_1..y_t) — its final row uses
# data only THROUGH the window's end (no smoothing / no backward pass → no peek).
filter_lowvol <- function(win, Pi, delta, pm, lv) {
  fb <- forwardback(win, Pi, delta, "norm", pm)
  la <- fb$logalpha[length(win), ]
  w <- exp(la - max(la))
  s <- sum(w)
  if (!is.finite(s) || s <= 0) return(NA_real_)
  (w / s)[lv]
}

frozen <- NULL              # last successful fit's {Pi, delta, pm}
lowvol_state <- NA_integer_ # index of the smallest-variance state in `frozen`

# pos[k] = exposure formed at CLOSE of day k (filtered posterior over data THROUGH k).
pos <- rep(0, n)
for (k in seq_len(n - 1L)) {   # pos[n] is unused (it would earn a non-existent r[n+1])
  if (k < W) next
  win <- r[(k - W + 1L):k]     # exactly W returns ending on day k — PIT: no data after k

  if ((k - W) %% REFIT_EVERY == 0L) {
    hmm <- tryCatch(fit_hmm(win), error = function(e) NULL)
    if (!is.null(hmm)) {
      sds <- hmm$pm$sd
      if (all(is.finite(sds)) && all(sds > 0) && (max(sds) / min(sds) >= SEP_MIN)) {
        frozen <- list(Pi = hmm$Pi, delta = hmm$delta, pm = hmm$pm)
        lowvol_state <- which.min(sds)   # STABLE label: smallest conditional variance
      }
      # A non-converged / degenerate / poorly-separated refit keeps the previous
      # block's params + lock (never fabricated, never an ambiguous label flip).
    }
  }

  if (is.null(frozen) || is.na(lowvol_state)) next
  p_low <- tryCatch(filter_lowvol(win, frozen$Pi, frozen$delta, frozen$pm, lowvol_state),
                    error = function(e) NA_real_)
  if (is.finite(p_low)) pos[k] <- max(min(p_low, 1), 0)   # exposure clamped to [0, 1]
}

# Realize: exposure decided at close of t-1 earns day-t return (pos[t-1] · ret[t]).
# Emit only post-warmup days — the pos=0 warm-up prefix is not a decided-flat
# position; padding the series with 0.0 rows inflates the scored sample.
port <- pos[seq_len(n - 1L)] * r[2:n]
keep <- seq.int(W + 1L, n - 1L)
rstrat_write_returns(opts$out, idx$date[keep + 1L], port[keep])
