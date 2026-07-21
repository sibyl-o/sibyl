#!/usr/bin/env Rscript
# Strategy: Ornstein-Uhlenbeck single-name mean-reversion (base R).
#
# Per ticker we fit a discrete OU / AR(1) to the trailing log-price window
#   x_t = a + b*x_{t-1} + eps_t   (0<b<1 ⇒ mean-reverting):
# long-run mean theta = a/(1-b), speed kappa = -log(b), half-life = log2/kappa,
# equilibrium std sigma_eq = sd(eps)/sqrt(1-b^2). The dislocation z-score is
#   z_t = (x_t - theta)/sigma_eq.
# Cross-sectional book: LONG names with z < -K (below equilibrium, expected to
# revert up), SHORT z > +K, magnitude ∝ 1/half-life (favor faster reverters),
# then demeaned (dollar-neutral) and gross-normalized (sum|w|=1). Only names whose
# fitted half-life sits in a sane band [2,60]d trade — this filters unit-root
# trenders (b≈1 ⇒ huge half-life) and pure noise. Realize against next-day return.

# Base R only (lm/sd from the always-attached stats). _common.R's own library()
# calls (nanoparquet/jsonlite) are the loud-fail points; none is needed here.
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

# PIT per-ticker signal: for each day j, the signed raw weight (-sign(z)*1/half-life)
# formed from an OU fit using log-prices THROUGH day j — to be realized on day j+1.
# NA on days with no valid fit, out-of-band half-life, or |z| <= K (no position).
per_ticker_signal <- function(px) {
  n <- nrow(px)
  if (n < W + 1L) return(NULL)           # not enough history for a full-window fit
  x <- log(px$close)                     # log-price
  sig <- rep(NA_real_, n)
  theta <- NA_real_; sigma_eq <- NA_real_; hl <- NA_real_; have <- FALSE
  for (j in seq_len(n)) {
    if (j < W) next
    # Refit on cadence, or keep retrying whenever we currently hold no valid params.
    if (!have || ((j - W) %% REFIT_EVERY == 0L)) {
      win <- x[(j - W + 1L):j]           # PIT: only data through day j
      yv <- win[-1L]; xl <- win[-length(win)]
      fit <- tryCatch(lm(yv ~ xl), error = function(e) NULL)
      have <- FALSE
      if (!is.null(fit)) {
        cf <- coef(fit)
        a <- unname(cf[1L]); b <- unname(cf[2L])
        if (is.finite(a) && is.finite(b) && b > 0 && b < 1) {
          se <- sd(residuals(fit))
          denom <- 1 - b * b
          if (is.finite(se) && se > 0 && denom > 0) {
            th <- a / (1 - b)
            seq_val <- se / sqrt(denom)
            h <- log(2) / (-log(b))
            if (is.finite(th) && is.finite(seq_val) && seq_val > 0 &&
                is.finite(h) && h > 0) {
              theta <- th; sigma_eq <- seq_val; hl <- h; have <- TRUE
            }
          }
        }
      }
    }
    if (!have) next
    if (hl < HL_MIN || hl > HL_MAX) next
    z <- (x[j] - theta) / sigma_eq       # dislocation using CURRENT log-price
    if (!is.finite(z) || abs(z) <= K) next
    sig[j] <- -sign(z) * (1 / hl)        # z<-K ⇒ long (+); z>+K ⇒ short (−)
  }
  data.frame(date = px$date, sig = sig)
}

tickers <- rstrat_universe(opts$data_dir)

# Collect PIT daily returns + OU signal per ticker.
rets <- list(); sigs <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < W + 2L) next
  sg <- tryCatch(per_ticker_signal(px), error = function(e) NULL)
  if (is.null(sg) || all(!is.finite(sg$sig))) next   # no gated day ⇒ contributes nothing
  r <- diff(px$close) / head(px$close, -1)
  rets[[t]] <- data.frame(date = px$date[-1], ret = r)
  sigs[[t]] <- sg
}
if (length(rets) < MIN_NAMES) {
  # Too thin to form a cross-section — a no-signal result, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

# Align returns and signals into wide [date × ticker] matrices.
all_dates <- sort(unique(do.call(c, lapply(rets, function(d) d$date))))
if (length(all_dates) < 2) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
nm <- names(rets)
retmat <- matrix(NA_real_, length(all_dates), length(nm),
                 dimnames = list(as.character(all_dates), nm))
sigmat <- matrix(NA_real_, length(all_dates), length(nm),
                 dimnames = list(as.character(all_dates), nm))
for (t in nm) {
  d <- rets[[t]]
  ri <- match(as.character(d$date), rownames(retmat))
  rk <- !is.na(ri)
  retmat[ri[rk], t] <- d$ret[rk]
  s <- sigs[[t]]
  si <- match(as.character(s$date), rownames(sigmat))   # a ticker's 1st date has no
  sk <- !is.na(si)                                       # return row — drop such rows
  sigmat[si[sk], t] <- s$sig[sk]
}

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
  raw <- s[ok]
  w <- raw - mean(raw)                 # dollar-neutral
  gross <- sum(abs(w))
  if (!is.finite(gross) || gross <= 0) next
  w <- w / gross                       # gross-normalized to 1
  port[i] <- sum(w * rr[ok])
  traded[i] <- TRUE
}

first <- which(traded)[1]
if (is.na(first)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
idxs <- first:length(all_dates)
rstrat_write_returns(opts$out, all_dates[idxs], port[idxs])
