#!/usr/bin/env Rscript
# Strategy: Ornstein-Uhlenbeck single-name mean-reversion (base R).
#
# Per ticker we fit a discrete OU / AR(1) to the trailing log-price window
#   x_t = a + b*x_{t-1} + eps_t   (0<b<1 ⇒ mean-reverting)
# using the SHARED rstrat_fit_ar1 convention from _common.R (moment estimators,
# n-2 residual variance) — this supersedes the file's old lm()/sd(residuals)
# fit: a and b are numerically identical, sigma_eq is marginally larger (n-2 vs
# n-1 denominator), an intended unification. Long-run mean theta = a/(1-b),
# half-life = log2/(-log b), equilibrium std sigma_eq = sd(eps)/sqrt(1-b^2).
# The dislocation z-score is
#   z_t = (x_t - theta)/sigma_eq.
# Cross-sectional book: LONG names with z < -K (below equilibrium, expected to
# revert up), SHORT z > +K, magnitude ∝ 1/half-life (favor faster reverters),
# then demeaned (dollar-neutral) and gross-normalized (sum|w|=1). Only names whose
# fitted half-life sits in a sane band [2,60]d trade — this filters unit-root
# trenders (b≈1 ⇒ huge half-life) and pure noise. Realize against next-day return
# (halt-gap guarded: returns spanning > GAP_MAX_CAL_DAYS calendar days are
# dropped by the shared loader, not spliced in as 1-day moves).

# Base R + _common.R helpers. _common.R's own library() calls
# (nanoparquet/jsonlite) are the loud-fail points; nothing else is needed here.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L            # rolling window for the OU fit (~1 trading year)
REFIT_EVERY <- 21L   # re-fit cadence (~monthly) — reuse theta/half-life between fits
HL_MIN <- 2.0        # half-life band (trading days): drop ultra-fast noise …
HL_MAX <- 60.0       #  … and unit-root/trending names (b≈1 ⇒ enormous half-life)
K <- 1.0             # z-score entry threshold, in equilibrium-sigma units
MIN_NAMES <- 3L      # minimum active cross-section to form a dollar-neutral book

# PIT per-ticker signal from a logp frame (date, val=log close): for each day j,
# the signed raw weight (-sign(z)*1/half-life) formed from an OU fit using
# log-prices THROUGH day j — to be realized on day j+1. NA on days with no valid
# fit, out-of-band half-life, or |z| <= K (no position).
per_ticker_signal <- function(lp) {
  n <- nrow(lp)
  if (n < W + 1L) return(NULL)           # not enough history for a full-window fit
  x <- lp$val                            # log-price
  sig <- rep(NA_real_, n)
  theta <- NA_real_; sigma_eq <- NA_real_; hl <- NA_real_; have <- FALSE
  for (j in seq_len(n)) {
    if (j < W) next
    # Refit on cadence, or keep retrying whenever we currently hold no valid params.
    if (!have || ((j - W) %% REFIT_EVERY == 0L)) {
      fit <- rstrat_fit_ar1(x[(j - W + 1L):j])   # PIT: only data through day j
      have <- !is.null(fit)              # a failed refit CLEARS stale params
      if (have) {
        theta <- fit$mu; sigma_eq <- fit$sigma_eq; hl <- fit$halflife_days
      }
    }
    if (!have) next
    if (hl < HL_MIN || hl > HL_MAX) next
    z <- (x[j] - theta) / sigma_eq       # dislocation using CURRENT log-price
    if (!is.finite(z) || abs(z) <= K) next
    sig[j] <- -sign(z) * (1 / hl)        # z<-K ⇒ long (+); z>+K ⇒ short (−)
  }
  data.frame(date = lp$date, sig = sig)
}

emit_empty <- function() {
  # Too thin to form a cross-section — a no-signal result, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

# Shared scaffold: the logp panel's per-name frames drive the OU fits (each
# frame is that name's OWN PIT price-date axis, so the window indexing is
# identical to the old per-ticker close loop); the ret panel supplies
# realization returns (halt-gap guarded). Both are used via $frames and
# re-aligned below over the signal-gated subset only, so the date axis spans
# KEPT names — exactly the old scaffold's axis, not the whole universe's.
logp <- rstrat_panel(opts$data_dir, opts$as_of, value = "logp",
                     align = "union", min_names = MIN_NAMES)
retp <- rstrat_panel(opts$data_dir, opts$as_of, value = "ret",
                     align = "union", min_names = MIN_NAMES)
if (is.null(logp) || is.null(retp)) emit_empty()

# Per-ticker OU signal; keep only names with at least one gated day AND returns.
sigs <- list()
for (t in names(logp$frames)) {
  lp <- logp$frames[[t]]
  if (nrow(lp) < W + 2L || is.null(retp$frames[[t]])) next
  sg <- tryCatch(per_ticker_signal(lp), error = function(e) NULL)
  if (is.null(sg) || all(!is.finite(sg$sig))) next   # no gated day ⇒ contributes nothing
  sigs[[t]] <- sg
}
if (length(sigs) < MIN_NAMES) emit_empty()
keep <- names(sigs)

# Wide [date × ticker] matrices over the kept names. Row-date conventions:
# retmat rows are dated at the return's REALIZATION date (rstrat_panel/
# rstrat_load_returns convention — same as the old diff(close) offset); sig
# rows sit on each name's full price-date axis. Re-indexing the signal
# alignment onto the return axis drops each name's first price date (which has
# no return row) — the old match()-based assignment's behavior. Every return
# date is a price date of a kept name, so the subscript is total.
ral <- rstrat_align(retp$frames[keep], "union")
sal <- rstrat_align(sigs, "union")
if (is.null(ral) || is.null(sal)) emit_empty()
all_dates <- ral$dates
retmat <- ral$mat
sigmat <- sal$mat[as.character(all_dates), keep, drop = FALSE]

# Realize day t with the OU book formed as-of day t-1 (no look-ahead): demean the
# signed weights (dollar-neutral), gross-normalize (sum|w|=1), then dot with day-t
# returns. Flat 0.0 on days without a book; drop the leading never-traded region.
port <- rep(0, length(all_dates))
traded <- rep(FALSE, length(all_dates))
for (i in 2:length(all_dates)) {
  s <- sigmat[i - 1L, ]
  rr <- retmat[i, ]
  ok <- is.finite(s) & is.finite(rr) & s != 0
  if (sum(ok) < MIN_NAMES) next
  w <- rstrat_neutralize_weights(s[ok])  # dollar-neutral, sum|w|=1
  if (is.null(w)) next                   # degenerate gross ⇒ no book today
  port[i] <- sum(w * rr[ok])
  traded[i] <- TRUE
}

first <- which(traded)[1]
if (is.na(first)) emit_empty()
idxs <- first:length(all_dates)
rstrat_write_returns(opts$out, all_dates[idxs], port[idxs])
