# Shared helpers for Sibyl R strategies.
#
# Every strategy is an Rscript invoked by sibyl.research.r_strategy_runner as:
#   Rscript <strategy>.R --as-of YYYY-MM-DD --data-dir <dir> --out <returns.jsonl>
# and must write a daily fractional-return JSONL ({"date":...,"return":...} per
# line) using a POINT-IN-TIME backtest (no data after --as-of). Contract details:
# r_strategies/CONTRACT.md.

# nanoparquet (pure C, zero system deps) rather than arrow: arrow's libarrow
# C++ source build is a 20-30 min, fragile provision on a fresh host (the gmk
# R-package tax), whereas nanoparquet installs in seconds and reads these
# pandas/pyarrow-written files fine.
suppressMessages(library(nanoparquet))
suppressMessages(library(jsonlite))

# Parse the standard --as-of / --data-dir / --out flags from the command line.
# --as-of and --out are REQUIRED and fail LOUDLY when missing/duplicated: a NULL
# as_of would silently disable every date<=as_of PIT filter downstream and run
# the backtest on future-inclusive data while exiting 0 — the exact silent
# contract breach CONTRACT.md rule 1 exists to prevent.
rstrat_parse_args <- function() {
  args <- commandArgs(trailingOnly = TRUE)
  get_opt <- function(flag, default = NULL) {
    i <- which(args == flag)
    if (length(i) > 1) stop("duplicated flag: ", flag)   # 2nd copy would silently win NULL
    if (length(i) == 1 && i < length(args)) args[i + 1] else default
  }
  opts <- list(
    as_of    = get_opt("--as-of"),
    data_dir = get_opt("--data-dir", "data/equities/prices"),
    out      = get_opt("--out")
  )
  if (is.null(opts$as_of)) stop("--as-of is required (PIT cutoff; NULL would disable the date filter)")
  if (is.null(opts$out)) stop("--out is required")
  opts
}

# Tickers available in the price cache (parquet stems).
rstrat_universe <- function(data_dir) {
  files <- list.files(data_dir, pattern = "\\.parquet$", full.names = FALSE)
  sub("\\.parquet$", "", files)
}

# Point-in-time (date, close) for one ticker: rows on/before as_of, ascending,
# finite + strictly-positive closes only. NULL if absent/empty.
rstrat_load_prices <- function(data_dir, ticker, as_of = NULL) {
  path <- file.path(data_dir, paste0(ticker, ".parquet"))
  if (!file.exists(path)) return(NULL)
  df <- as.data.frame(read_parquet(path))
  df$date <- as.Date(df$date)
  if (!is.null(as_of)) df <- df[df$date <= as.Date(as_of), ]
  df <- df[order(df$date), c("date", "close")]
  df <- df[is.finite(df$close) & df$close > 0, ]
  if (nrow(df) == 0) return(NULL)
  df
}

# Write a daily fractional-return series as JSONL. Non-finite returns are dropped
# (a strategy emits 0.0 for a flat day, not NA). Returns the count written.
rstrat_write_returns <- function(out_path, dates, returns) {
  keep <- is.finite(returns)
  dates <- dates[keep]
  returns <- returns[keep]
  dir.create(dirname(out_path), showWarnings = FALSE, recursive = TRUE)
  con <- file(out_path, "w")
  on.exit(close(con))
  for (i in seq_along(returns)) {
    writeLines(
      toJSON(list(date = as.character(dates[i]), return = returns[i]), auto_unbox = TRUE),
      con
    )
  }
  invisible(length(returns))
}

# Equal-weight daily market index across the universe: a data.frame(date, ret,
# price) where price is the cumulative (1+ret) level (starts at 1). PIT — only
# data on/before as_of. NULL if fewer than `min_names` names are available.
# Shared by the single-series timing strategies (EVT / Kalman / GARCH).
#
# Per-date coverage floor: only dates where >= min_names names actually have a
# return are kept. Without it the real price cache's sparse prefix (a handful of
# tickers reach back to 2019; the bulk starts 2020-07) made the "market index"
# literally 1-5 stocks for its first ~year — a single-name, survivor-selected
# series silently fed to every index-timing strategy as the market.
rstrat_market_index <- function(data_dir, as_of = NULL, min_names = 20) {
  tickers <- rstrat_universe(data_dir)
  rets <- list()
  for (t in tickers) {
    px <- rstrat_load_prices(data_dir, t, as_of)
    if (is.null(px) || nrow(px) < 2) next
    rets[[t]] <- data.frame(date = px$date[-1], ret = diff(px$close) / head(px$close, -1))
  }
  if (length(rets) < min_names) return(NULL)
  all_dates <- sort(unique(do.call(c, lapply(rets, function(d) d$date))))
  mat <- matrix(NA_real_, length(all_dates), length(rets),
                dimnames = list(as.character(all_dates), names(rets)))
  for (t in names(rets)) {
    mat[match(as.character(rets[[t]]$date), rownames(mat)), t] <- rets[[t]]$ret
  }
  coverage <- rowSums(is.finite(mat))
  keep <- coverage >= min_names
  if (!any(keep)) return(NULL)
  mat <- mat[keep, , drop = FALSE]
  all_dates <- all_dates[keep]
  idx <- rowMeans(mat, na.rm = TRUE)
  idx[!is.finite(idx)] <- 0
  data.frame(date = all_dates, ret = idx, price = cumprod(1 + idx))
}

# PIT-safe universe cap: keep the `n_keep` series with the longest history
# measured ONLY through `t0` (the backtest's selection date — typically the day
# the first estimation window completes), never through --as-of. Ranking by
# full-sample length through as_of selects names on their post-t0 survival
# (survivorship look-ahead): a name that delisted mid-sample is excluded from
# early backtest days when it was alive and competitive, inflating PSR. Ranking
# through t0 uses only information available when trading starts, and is
# therefore PIT for every traded day > t0. Each `series[[i]]` needs a $date.
rstrat_cap_by_history <- function(series, n_keep, t0) {
  if (length(series) <= n_keep) return(series)
  lens <- vapply(series, function(s) sum(s$date <= t0), numeric(1))
  series[order(lens, decreasing = TRUE)[seq_len(n_keep)]]
}

# The selection date for rstrat_cap_by_history: the `window_len`-th earliest
# distinct date across the candidate series (the first day an estimation window
# of that length could complete). NULL when there is not enough history yet.
rstrat_selection_date <- function(series, window_len) {
  u <- sort(unique(do.call(c, lapply(series, function(s) s$date))))
  if (length(u) < window_len) return(NULL)
  u[window_len]
}

# Worker count for the strategies' embarrassingly-parallel inner loops (per-pair
# copula fits, per-name OU/quantile fits, pairwise transfer-entropy). Defaults to
# ALL logical cores — the box is dedicated to the weekly tournament run.
# SIBYL_RSTRAT_CORES overrides it (e.g. the runner caps per-strategy cores when it
# starts running strategies concurrently, to avoid oversubscription). mclapply
# forks on Unix (gmk/mac); on Windows it degrades to 1 core, which is fine — the
# harness is Unix-only.
rstrat_cores <- function() {
  v <- suppressWarnings(as.integer(Sys.getenv("SIBYL_RSTRAT_CORES", "")))
  if (!is.na(v) && v >= 1L) return(v)
  d <- parallel::detectCores(logical = TRUE)   # can return NA on some containers
  if (is.na(d) || d < 1L) 1L else d
}
