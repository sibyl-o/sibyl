#!/usr/bin/env Rscript
# NULL SLEEVE (wave-2 P0): PIT equal-weight universe index, held passively.
# kind="null" in roster.toml — permanently promotion-ineligible + non-cullable
# (Task 10's trial-accounting rule: nulls DO count in n_trials, intentionally,
# as a harder/more-conservative promotion bar).
#
# Purpose: anchors the DSR n_trials and exposes benchmark mis-specification —
# if this "strategy" (no signal at all — always long the whole universe)
# ranks near the top of the tournament, the tournament is rewarding beta, not
# timing/selection skill.
#
# Position: always long the full equal-weight universe index; no signal, no
# lag. Realized return = the index's own daily return exactly as
# rstrat_market_index computes it (PIT + halt-gap + per-date coverage floor
# already applied upstream in _common.R) — never re-derived via
# diff(price)/head(price,-1), which would just reconstruct idx$ret with an
# extra floating-point round-trip and silently drop its first row.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

# production default coverage floor — the nulls must see the SAME index every real sleeve sees
MIN_NAMES <- 20L

idx <- rstrat_market_index(opts$data_dir, opts$as_of, min_names = MIN_NAMES)
if (is.null(idx) || nrow(idx) < 2L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

rstrat_write_returns(opts$out, idx$date, idx$ret)
