# Shared helpers for Sibyl R strategies.
#
# Every strategy is an Rscript invoked by sibyl.research.r_strategy_runner as:
#   Rscript <strategy>.R --as-of YYYY-MM-DD --data-dir <dir> --out <returns.jsonl>
# and must write a daily fractional-return JSONL ({"date":...,"return":...} per
# line) using a POINT-IN-TIME backtest (no data after --as-of). Contract details:
# r_strategies/CONTRACT.md.

suppressMessages(library(arrow))
suppressMessages(library(jsonlite))

# Parse the standard --as-of / --data-dir / --out flags from the command line.
rstrat_parse_args <- function() {
  args <- commandArgs(trailingOnly = TRUE)
  get_opt <- function(flag, default = NULL) {
    i <- which(args == flag)
    if (length(i) == 1 && i < length(args)) args[i + 1] else default
  }
  list(
    as_of    = get_opt("--as-of"),
    data_dir = get_opt("--data-dir", "data/equities/prices"),
    out      = get_opt("--out")
  )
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
