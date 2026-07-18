#!/usr/bin/env Rscript
# Strategy: Internal Bar Strength (IBS) exhaustion mean-reversion (base R).
#
# IBS = (close-low)/(high-low) locates the close within the day's range; a low
# IBS (close near the low) after a slide below a volatility-scaled floor flags a
# short-term exhaustion bottom that tends to snap back. We enter long only when a
# name is BOTH oversold-in-bar (IBS < 0.3) AND has closed below a lower band
# = RollingMax(high,10) - 2.5*RollingMean(high-low,25), then exit the moment it
# closes above the prior bar's high (the reversion has fired). Cross-sectional:
# each day hold the currently-triggered names equal-weight; most days nothing is
# triggered -> a low time-in-market, flat-0.0-heavy series (as intended).
#
# Signal:  long_{i,t} = state decided from bar t-1 (enter/exit rules on t-1 data)
# Return:  port_t = mean_{i in held_t} r_{i,t}   (0.0 when no name is held)
# PIT:     the position over day t uses only OHLC through t-1; realize r_t.

# Base R only (no specialist package). read_parquet comes from nanoparquet, which
# _common.R already loads; there is no extra library() to fail loudly here.
this_file <- sub("^--file=", "", grep("^--file=", commandArgs(FALSE), value = TRUE))
this_dir <- if (length(this_file)) dirname(normalizePath(this_file)) else "r_strategies"
source(file.path(this_dir, "_common.R"))

opts <- rstrat_parse_args()
stopifnot(!is.null(opts$out))

IBS_ENTRY          <- 0.30  # only enter when the close sits in the bottom 30% of the bar
BAND_HIGH_LOOKBACK <- 10L   # RollingMax(high) window — the recent swing high anchor
BAND_RANGE_LOOKBACK <- 25L  # RollingMean(high-low) window — the range/vol scale
BAND_K             <- 2.5   # band width in average-range units below the swing high
MIN_HISTORY        <- BAND_RANGE_LOOKBACK  # bars needed before the band is defined
MIN_NAMES          <- 5L    # too few names in the cache -> a no-signal (empty) result

# Rolling mean over a trailing k-window (cumsum, O(n)); NA until the window fills.
roll_mean <- function(x, k) {
  n <- length(x)
  out <- rep(NA_real_, n)
  if (n < k) return(out)
  csx <- c(0, cumsum(x))  # csx[i+1] = sum(x[1:i])
  idx <- k:n
  out[idx] <- (csx[idx + 1L] - csx[idx - k + 1L]) / k
  out
}

# Rolling max over a trailing k-window; NA until the window fills.
roll_max <- function(x, k) {
  n <- length(x)
  out <- rep(NA_real_, n)
  if (n < k) return(out)
  for (i in k:n) out[i] <- max(x[(i - k + 1L):i])
  out
}

# PIT OHLC for one ticker: rows on/before as_of, ascending, sane bars only.
load_ohlc <- function(data_dir, ticker, as_of) {
  path <- file.path(data_dir, paste0(ticker, ".parquet"))
  if (!file.exists(path)) return(NULL)
  df <- as.data.frame(read_parquet(path))
  if (!all(c("date", "high", "low", "close") %in% names(df))) return(NULL)
  df$date <- as.Date(df$date)
  if (!is.null(as_of)) df <- df[df$date <= as.Date(as_of), ]
  df <- df[order(df$date), , drop = FALSE]
  ok <- is.finite(df$high) & is.finite(df$low) & is.finite(df$close) &
    df$close > 0 & df$low > 0 & df$high >= df$low
  df <- df[ok, c("date", "high", "low", "close"), drop = FALSE]
  if (nrow(df) < 2) return(NULL)
  df
}

# Per-name enter/exit state machine -> data.frame(date, pos, ret) of realized days.
# state[s] = long at END of bar s (i.e. held over day s+1). pos over day t is
# state[t-1], so every position is decided strictly from bars <= t-1.
name_positions <- function(df) {
  m <- nrow(df)
  rng <- df$high - df$low
  ibs <- (df$close - df$low) / rng
  ibs[!is.finite(ibs)] <- NA_real_  # zero-range bar -> IBS undefined, no entry
  lower_band <- roll_max(df$high, BAND_HIGH_LOOKBACK) -
    BAND_K * roll_mean(rng, BAND_RANGE_LOOKBACK)

  entry <- is.finite(df$close) & is.finite(lower_band) & is.finite(ibs) &
    (df$close < lower_band) & (ibs < IBS_ENTRY)

  state <- logical(m)
  prev <- FALSE
  for (s in seq_len(m)) {
    if (prev) {
      # currently long: exit when today's close clears the prior bar's high
      exit_now <- s >= 2L && is.finite(df$close[s]) && is.finite(df$high[s - 1L]) &&
        df$close[s] > df$high[s - 1L]
      cur <- !exit_now
    } else {
      cur <- isTRUE(entry[s])
    }
    state[s] <- cur
    prev <- cur
  }

  ret <- c(NA_real_, diff(df$close) / head(df$close, -1L))  # ret[s] over day s
  pos_over <- c(FALSE, state[seq_len(m - 1L)])              # pos over day s = state[s-1]
  idx <- 2:m
  out <- data.frame(
    date = df$date[idx],
    pos = as.integer(pos_over[idx]),
    ret = ret[idx]
  )
  out[is.finite(out$ret), , drop = FALSE]
}

tickers <- rstrat_universe(opts$data_dir)

frames <- list()
n_names <- 0L
for (t in tickers) {
  df <- tryCatch(load_ohlc(opts$data_dir, t, opts$as_of), error = function(e) NULL)
  if (is.null(df) || nrow(df) < MIN_HISTORY + 1L) next  # need the band + a return day
  rows <- tryCatch(name_positions(df), error = function(e) NULL)
  if (is.null(rows) || nrow(rows) == 0) next
  n_names <- n_names + 1L
  frames[[t]] <- rows
}

if (n_names < MIN_NAMES || length(frames) == 0) {
  # Too thin a universe to form the cross-section — a no-signal, not an error.
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

combined <- do.call(rbind, frames)
combined <- combined[is.finite(combined$ret), , drop = FALSE]
if (nrow(combined) == 0) {
  rstrat_write_returns(opts$out, as.Date(character(0)), numeric(0))
  quit(status = 0)
}

# Equal-weight the held names each day; 0.0 on days with nothing held (flat).
dstr <- as.character(combined$date)
num <- tapply(combined$pos * combined$ret, dstr, sum)  # sum of held returns
den <- tapply(combined$pos, dstr, sum)                 # count of held names
den <- den[names(num)]
dates <- as.Date(names(num))
port <- ifelse(den > 0, num / den, 0)
o <- order(dates)

rstrat_write_returns(opts$out, dates[o], as.numeric(port)[o])
