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

# Aligned daily-return matrix for the TOP_N longest-history names (shared calendar,
# via the consolidated loaders: PIT + halt-gap guarded).
series <- list()
for (t in rstrat_universe(opts$data_dir)) {
  d <- rstrat_load_returns(opts$data_dir, t, opts$as_of)
  if (is.null(d) || nrow(d) < W + 1L) next
  series[[t]] <- d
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

al <- rstrat_align(series, "intersect")
if (is.null(al) || nrow(al$mat) < W + REFIT_EVERY + 1L) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0)); quit(status = 0)
}
R <- al$mat
all_dates <- al$dates
n <- nrow(R)

# --- weekly TE-network refits, ALL IN PARALLEL (review parallelization,
# 2026-07-21). Each refit's net-flow vector is a pure function of its
# strictly-prior window (calc_ete's surrogate RNG is pinned per call via
# seed=TE_SEED, so forking cannot change results); the te_net carry-forward
# between refits is replayed sequentially below with the ORIGINAL semantics
# (assigned unconditionally at each refit day, exactly as the serial loop did).
net_for <- function(d) {
  # Top-level tryCatch (panel hardening, 2026-07-22): a FORK-level failure
  # (OOM/signal/pre-loop error) degrades to this refit's all-NA vector instead
  # of a try-error object bubbling out of mclapply — the per-name tryCatches
  # below still give serial-identical partial-NA behavior on the normal path.
  tryCatch({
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
    net
  }, error = function(e) rep(NA_real_, ncol(R)))
}
refit_ds <- seq.int(W + 1L, n)
refit_ds <- refit_ds[(refit_ds - W - 1L) %% REFIT_EVERY == 0L]
net_list <- parallel::mclapply(refit_ds, net_for, mc.cores = rstrat_cores())
names(net_list) <- as.character(refit_ds)

port <- rep(NA_real_, n)               # preallocated; NA = non-traded day (helper drops)
te_net <- rep(NA_real_, ncol(R))       # per-name net information out-flow to the index
have_book <- FALSE
lead_cut <- NA_real_
leaders <- logical(ncol(R))
fw <- numeric(0)

for (d in (W + 1L):n) {
  key <- as.character(d)
  if (key %in% names(net_list)) {
    nl <- net_list[[key]]
    # try-error safe: a failed fork slot degrades to all-NA (name-dropped), same
    # as the serial tryCatch path — never fabricated.
    te_net <- if (is.numeric(nl) && length(nl) == ncol(R)) nl else rep(NA_real_, ncol(R))
    # Refit-invariant derivations live HERE, not in the daily loop (review
    # cleanup): ok/lead_cut/leaders/fw are pure functions of te_net.
    ok <- is.finite(te_net)
    if (sum(ok) >= MIN_NAMES) {
      # leaders = top-half net out-flow; followers converge to their recent move.
      lead_cut <- median(te_net[ok])
      leaders <- ok & (te_net >= lead_cut)
      # Follower-ness (low net out-flow → positive), centered on the ok names.
      fw <- -(te_net[ok] - mean(te_net[ok]))
      have_book <- sum(leaders) >= 1L
    } else {
      have_book <- FALSE
    }
  }
  if (!have_book) next

  recent    <- R[(d - MOVE_LOOKBACK):(d - 1L), , drop = FALSE]  # recent move, data ≤ t-1
  name_move <- apply(recent, 2, function(v) prod(1 + v) - 1)
  leader_move <- mean(name_move[leaders])
  if (!is.finite(leader_move)) next

  # Long followers in the leaders' recent-move direction, short the leaders —
  # dollar-neutral + gross-normalized via the shared helper (identical math:
  # fw is already centered, so the helper's demean is a no-op + gross-norm).
  ok <- is.finite(te_net)
  w <- rstrat_neutralize_weights(fw * leader_move)
  if (is.null(w)) next

  realized <- R[d, ok]
  if (any(!is.finite(realized))) next
  port[d] <- sum(w * realized)
}

valid <- is.finite(port)
rstrat_write_returns(opts$out, all_dates[valid], port[valid])
