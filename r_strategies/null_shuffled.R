#!/usr/bin/env Rscript
# NULL SLEEVE (wave-2 P0): the equal-weight index return series block-shuffled
# (5-day blocks, FIXED seed) — marginals preserved, temporal structure
# destroyed. The "no timing skill is possible here" null: its PSR estimates
# the tournament's false-positive floor.
# kind="null" in roster.toml — permanently promotion-ineligible + non-cullable
# (Task 10's trial-accounting rule: nulls DO count in n_trials, intentionally,
# as a harder/more-conservative promotion bar).
#
# Determinism is the entire point of this sleeve: set.seed(20260723) is fixed
# so re-running it against the same panel/as-of reproduces byte-identical
# output — a "frozen" null, not a fresh random draw per tournament round.
#
# CAVEAT (panel): frozen means per-(as_of, panel) — NOT longitudinally stable.
# The permutation depends on the series LENGTH, so as new weeks extend the
# index, earlier shuffled returns change too. Fine for a false-positive floor
# (expected Sharpe ~0 either way); do NOT treat its per-date history as a PIT
# series.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

# production default coverage floor — the nulls must see the SAME index every real sleeve sees
MIN_NAMES <- 20L
BLOCK_LEN <- 5L    # block size for the block-bootstrap shuffle
SEED <- 20260723L  # FIXED — this null must be byte-identical across runs

idx <- rstrat_market_index(opts$data_dir, opts$as_of, min_names = MIN_NAMES)
if (is.null(idx) || nrow(idx) < 2L * BLOCK_LEN) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

r <- idx$ret
n <- length(r)
set.seed(SEED)
blocks <- split(seq_len(n), ceiling(seq_len(n) / BLOCK_LEN))
r_shuf <- unlist(lapply(sample(blocks), function(ix) r[ix]), use.names = FALSE)

rstrat_write_returns(opts$out, idx$date, r_shuf[seq_len(n)])
