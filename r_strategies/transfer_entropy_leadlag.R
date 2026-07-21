#!/usr/bin/env Rscript
# Strategy: nonlinear lead-lag via transfer entropy (RTransferEntropy).
#
# Genuine R edge: RTransferEntropy computes Shannon *effective* transfer entropy
# (bias-corrected by shuffled surrogates) on discretized returns — a MODEL-FREE,
# nonlinear directional dependence that a linear VAR / Granger test cannot see.
# Each week we score every basket name's NET information out-flow to the basket
# index, ete(name->idx) - ete(idx->name): names with high net out-flow LEAD the
# market, names with low/negative out-flow FOLLOW it (they receive information).
# Thesis: followers lag-converge toward the leaders' recent move, so we go long
# followers in the leaders' recent-move direction and short the leaders (the
# already-realized leg) — dollar-neutral, gross-normalized.
#
# Signal:   net_i = ete(r_i -> idx) - ete(idx -> r_i)         (weekly refit)
#           fw_i  = -(net_i - mean net)                       (follower-ness, centered)
#           s_i   = fw_i * mean_recent_move(leaders)          (converge toward leaders)
# Sizing:   w = (s - mean s) / sum|s|                         (dollar-neutral, gross=1)
# Return:   port_t = Σ_i w_{i,t} · r_{i,t}   with w from data through t-1.

suppressMessages(library(RTransferEntropy))
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

W <- 252L             # trailing window for the transfer-entropy estimate (~1y of bins)
REFIT_EVERY <- 5L     # weekly TE-network refit — effective-TE + surrogates is expensive
TOP_N <- 20L          # basket size: O(N) TE calls to the index per refit, so keep it small
MOVE_LOOKBACK <- 5L   # horizon (1w) over which leaders "recently moved" and followers lag
TE_LAG <- 1L          # 1-day information lead-lag (lx = ly = 1)
TE_SHUFFLES <- 50L    # shuffled surrogates for the effective-TE bias correction
TE_SEED <- 1L         # fix the surrogate RNG so the backtest is reproducible
MIN_NAMES <- 6L       # need enough valid-TE names to split leaders vs followers

# Aligned daily-return matrix for the TOP_N longest-history names (shared calendar).
tickers <- rstrat_universe(opts$data_dir)
series <- list()
for (t in tickers) {
  px <- rstrat_load_prices(opts$data_dir, t, opts$as_of)
  if (is.null(px) || nrow(px) < W + 2L) next
  series[[t]] <- data.frame(date = px$date[-1], ret = diff(px$close) / head(px$close, -1))
}
# PIT basket selection: rank history ONLY through the first TE window's
# completion date — ranking through --as-of selects on post-t survival (leak).
t0 <- rstrat_selection_date(series, W)
if (is.null(t0)) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
series <- rstrat_cap_by_history(series, TOP_N, t0)
if (length(series) < MIN_NAMES) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}

all_dates <- as.Date(sort(Reduce(intersect, lapply(series, function(s) as.character(s$date)))))
if (length(all_dates) < W + REFIT_EVERY + 1L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
R <- sapply(series, function(s) s$ret[match(as.character(all_dates), as.character(s$date))])
n <- nrow(R)

port_dates <- as.Date(character(0))
port_rets  <- numeric(0)
te_net <- rep(NA_real_, ncol(R))   # cached per-name net information out-flow to the index

for (d in (W + 1L):n) {
  # --- weekly TE-network refit (expensive): net out-flow name -> basket index ---
  if ((d - W - 1L) %% REFIT_EVERY == 0L) {
    win <- R[(d - W):(d - 1L), , drop = FALSE]   # strictly-prior window (PIT)
    idx_win <- rowMeans(win)                     # equal-weight basket index
    net <- rep(NA_real_, ncol(R))
    for (j in seq_len(ncol(R))) {
      xj <- win[, j]
      out_flow <- tryCatch(
        calc_ete(xj, idx_win, lx = TE_LAG, ly = TE_LAG, entropy = "Shannon",
                 shuffles = TE_SHUFFLES, type = "quantiles", quantiles = c(5, 95),
                 seed = TE_SEED),
        error = function(e) NA_real_)
      in_flow <- tryCatch(
        calc_ete(idx_win, xj, lx = TE_LAG, ly = TE_LAG, entropy = "Shannon",
                 shuffles = TE_SHUFFLES, type = "quantiles", quantiles = c(5, 95),
                 seed = TE_SEED),
        error = function(e) NA_real_)
      net[j] <- out_flow - in_flow   # NA if either direction failed → name dropped
    }
    te_net <- net
  }

  ok <- is.finite(te_net)
  if (sum(ok) < MIN_NAMES) next

  # leaders = top-half net out-flow; their recent move is what followers converge to.
  lead_cut <- median(te_net[ok])
  leaders  <- ok & (te_net >= lead_cut)
  if (sum(leaders) < 1L) next

  recent    <- R[(d - MOVE_LOOKBACK):(d - 1L), , drop = FALSE]  # recent move, data ≤ t-1
  name_move <- apply(recent, 2, function(v) prod(1 + v) - 1)
  leader_move <- mean(name_move[leaders])
  if (!is.finite(leader_move)) next

  # Follower-ness (low net out-flow → positive): long the followers in the leaders'
  # recent-move direction, short the leaders (the already-realized leg). Demeaning
  # makes it exactly dollar-neutral; gross-normalize to a stable unit book.
  fw <- -(te_net[ok] - mean(te_net[ok]))
  s  <- fw * leader_move
  s  <- s - mean(s)
  gross <- sum(abs(s))
  if (!is.finite(gross) || gross <= 0) next
  w <- s / gross

  realized <- R[d, ok]
  if (any(!is.finite(realized))) next
  port_dates <- c(port_dates, all_dates[d])
  port_rets  <- c(port_rets, sum(w * realized))
}

rstrat_write_returns(opts$out, port_dates, port_rets)
