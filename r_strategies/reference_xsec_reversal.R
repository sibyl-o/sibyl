#!/usr/bin/env Rscript
# Reference strategy: cross-sectional 1-day reversal (package-free).
#
# A dollar-neutral daily strategy that buys yesterday's relative losers and sells
# yesterday's relative winners across the equity universe — the canonical
# short-horizon mean-reversion premium. Uses only base R + nanoparquet/jsonlite
# (the _common.R deps), so it validates the harness + contract end-to-end without any
# specialist package, and gives the flywheel a first real R entrant immediately.
#
# Signal:   w_{i,t} ∝ -(r_{i,t-1} - mean_t r_{·,t-1})         (demeaned reversal)
# Sizing:   gross-normalized to 1 (sum|w| = 1), so it is leverage-stable.
# Return:   port_t = Σ_i w_{i,t} · r_{i,t}                    (next-day realized)

this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

tickers <- rstrat_universe(opts$data_dir)

# Collect PIT daily returns per ticker → align into a wide [date × ticker] matrix.
rets <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < 2) next
  r <- diff(px$close) / head(px$close, -1)
  rets[[t]] <- data.frame(date = px$date[-1], ret = r)
}
if (length(rets) < 5) {
  # Too thin to form a cross-section — emit nothing (a no-signal, not an error).
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

all_dates <- sort(unique(do.call(c, lapply(rets, function(d) d$date))))
mat <- matrix(NA_real_, nrow = length(all_dates), ncol = length(rets),
              dimnames = list(as.character(all_dates), names(rets)))
for (t in names(rets)) {
  d <- rets[[t]]
  mat[match(as.character(d$date), rownames(mat)), t] <- d$ret
}

# For each day t (from the 2nd), weight by the demeaned negative of t-1 returns.
# PIT membership: the day-t book is formed from the t-1 cross-section ONLY —
# conditioning membership on day t's own return availability (the old
# `is.finite(cur)` term) dropped halted/missing names exactly on the days they
# would have realized the loss, overstating the reversal premium (review
# finding, 2026-07-18). A name with no day-t bar now stays in the book and
# realizes 0 for the day (flat carry), never re-selection.
port <- rep(NA_real_, length(all_dates))
for (i in 2:length(all_dates)) {
  prev <- mat[i - 1, ]
  cur <- mat[i, ]
  ok <- is.finite(prev)
  if (sum(ok) < 5) next
  signal <- -(prev[ok] - mean(prev[ok]))
  gross <- sum(abs(signal))
  if (gross <= 0) next
  w <- signal / gross
  realized <- cur[ok]
  realized[!is.finite(realized)] <- 0   # missing day-t bar: carry flat, realize 0
  port[i] <- sum(w * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])
