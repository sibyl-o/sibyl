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

# PIT + halt-gap-guarded daily returns, aligned into a wide [date × ticker]
# union matrix. Rows are dated at the return's REALIZATION date — the same
# convention the hand-rolled diff(close)/head(close,-1) matrix used here, so
# the day-t/day-(t-1) indexing below is unchanged. The gap guard is the
# intended halt-splice fix: multi-day gap returns are dropped, not spliced.
panel <- rstrat_panel(opts$data_dir, opts$as_of,
                      value = "ret", align = "union", min_names = 5)
if (is.null(panel)) {
  # Too thin to form a cross-section — emit nothing (a no-signal, not an error).
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  if (!is.null(opts$weights_out)) rstrat_write_weights(opts$weights_out, list())
  quit(status = 0)
}
all_dates <- panel$dates
mat <- panel$mat

# For each day t (from the 2nd), weight by the demeaned negative of t-1 returns.
# PIT membership: the day-t book is formed from the t-1 cross-section ONLY —
# conditioning membership on day t's own return availability (the old
# `is.finite(cur)` term) dropped halted/missing names exactly on the days they
# would have realized the loss, overstating the reversal premium (review
# finding, 2026-07-18). A name with no day-t bar now stays in the book and
# realizes 0 for the day (flat carry), never re-selection.
#
# Contract v2 (wave-2): weights_list[[t]] captures the EXACT book (post
# rstrat_neutralize_weights) used to realize port[i] at date all_dates[i], keyed
# at the date it was FORMED (all_dates[i - 1] — the day whose t-1 cross-section
# produced the signal). This is the same vector `w` the return sum below
# consumes, from the same pass — never a second code path.
port <- rep(NA_real_, length(all_dates))
weights_list <- list()
for (i in 2:length(all_dates)) {
  prev <- mat[i - 1, ]
  cur <- mat[i, ]
  ok <- is.finite(prev)
  if (sum(ok) < 5) next
  # Demean + gross-normalize the negated t-1 cross-section. Identical to the
  # former -(prev - mean(prev)) / gross: demeaning is affine-invariant, so
  # negate-then-demean == demean-then-negate. NULL (degenerate gross) skips
  # the day, exactly like the old `gross <= 0` gate.
  w <- rstrat_neutralize_weights(-prev[ok])
  if (is.null(w)) next
  weights_list[[as.character(all_dates[i - 1])]] <- w
  realized <- cur[ok]
  realized[!is.finite(realized)] <- 0   # missing day-t bar: carry flat, realize 0
  port[i] <- sum(w * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])

if (!is.null(opts$weights_out)) {
  rstrat_write_weights(opts$weights_out, weights_list)
}
