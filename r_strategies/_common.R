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
  flags <- c("--as-of", "--data-dir", "--out", "--weights-out")
  if (length(args) %% 2L != 0L) stop("each flag requires a value")
  if (length(args) > 0L) {
    keys <- args[seq.int(1L, length(args), by = 2L)]
    vals <- args[seq.int(2L, length(args), by = 2L)]
    if (any(!keys %in% flags)) stop("unknown flag: ", paste(keys[!keys %in% flags], collapse = ", "))
    if (any(!nzchar(vals) | startsWith(vals, "--"))) stop("each flag requires a non-empty value")
  }
  get_opt <- function(flag, default = NULL) {
    i <- which(args == flag)
    if (length(i) > 1) stop("duplicated flag: ", flag)   # 2nd copy would silently win NULL
    if (length(i) == 1 && i < length(args)) args[i + 1] else default
  }
  opts <- list(
    as_of       = get_opt("--as-of"),
    data_dir    = get_opt("--data-dir", "data/equities/prices"),
    out         = get_opt("--out"),
    weights_out = get_opt("--weights-out")
  )
  if (is.null(opts$as_of)) stop("--as-of is required (PIT cutoff; NULL would disable the date filter)")
  if (is.null(opts$out)) stop("--out is required")
  rstrat_validate_dates(opts$as_of, "--as-of")
  if (!dir.exists(opts$data_dir) || file.access(opts$data_dir, 4L) != 0L) {
    stop("--data-dir must be an existing, readable directory: ", opts$data_dir)
  }
  opts
}

# Deterministic per-run, PER-SLEEVE seed: same (as_of, strategy) => same RNG
# stream, so a re-run of the same vintage reproduces byte-identical output
# (weights/returns consistency disputes become decidable). strategy_name is
# REQUIRED in spirit: seeding every sleeve identically from as_of alone
# would draw the SAME random sequence in all stochastic sleeves — artificial
# cross-sleeve correlation the tournament would misread as structure (panel
# finding). Sleeves with any stochastic step MUST call this immediately
# after rstrat_parse_args(), passing their own script stem. The hash is
# position-weighted (character index as weight) so anagram strategy names
# (e.g. "strat_ab" vs "strat_ba") don't collide into one RNG stream.
rstrat_seed <- function(as_of, strategy_name, offset = 0L) {
  stopifnot(nzchar(strategy_name))  # REQUIRED: as_of-only seeding would give every sleeve one stream
  chars <- utf8ToInt(paste0(as_of, "|", strategy_name))
  # position-weighted so anagram names don't collide into one RNG stream
  h <- sum(chars * seq_along(chars)) %% 999983L
  set.seed(h * 1000L + offset)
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

# Validate the wire's ISO dates before opening an output file. In particular,
# as.Date alone accepts unpadded dates and can normalize invalid calendar days.
rstrat_validate_dates <- function(dates, context) {
  if (!(inherits(dates, "Date") || is.character(dates))) {
    stop(context, ": dates must be Date values or ISO date strings")
  }
  d <- as.character(dates)
  if (anyNA(d) || any(!grepl("^[0-9]{4}-[0-9]{2}-[0-9]{2}$", d))) {
    stop(context, ": dates must use YYYY-MM-DD")
  }
  parsed <- as.Date(d, format = "%Y-%m-%d")
  if (anyNA(parsed) || any(as.character(parsed) != d)) {
    stop(context, ": invalid calendar date")
  }
  if (is.unsorted(parsed, strictly = TRUE)) {
    stop(context, ": dates must be unique and strictly ascending")
  }
  invisible(d)
}

# Write a daily fractional-return series as JSONL. Invalid results fail before
# the previous artifact is touched; only an intentional flat day is 0.0.
rstrat_write_returns <- function(out_path, dates, returns) {
  if (!is.numeric(returns) || is.complex(returns) || !is.null(dim(returns)) ||
      any(!is.finite(returns))) {
    stop("rstrat_write_returns: returns must be a finite numeric vector")
  }
  if (length(dates) != length(returns)) stop("rstrat_write_returns: dates/returns length mismatch")
  rstrat_validate_dates(dates, "rstrat_write_returns")
  dir.create(dirname(out_path), showWarnings = FALSE, recursive = TRUE)
  con <- file(out_path, "w")
  on.exit(close(con))
  for (i in seq_along(returns)) {
    writeLines(
      toJSON(list(date = as.character(dates[i]), return = returns[i]),
              auto_unbox = TRUE, digits = NA),
      con
    )
  }
  invisible(length(returns))
}

# Contract v2 (wave-2): emit the book HELD OVER the next return interval.
# weights_list: named list keyed by date string -> named numeric vector of
# per-ticker weights. Validate ALL rows before opening the output, so an invalid
# leg cannot silently become a smaller position or an apparently valid cash day.
rstrat_write_weights <- function(out_path, weights_list) {
  if (!is.list(weights_list)) stop("rstrat_write_weights: expected a dated list of books")
  dates <- names(weights_list)
  if (length(weights_list) > 0L && is.null(dates)) {
    stop("rstrat_write_weights: books must be named by decision date")
  }
  rstrat_validate_dates(if (is.null(dates)) character(0) else dates, "rstrat_write_weights")
  for (d in dates) {
    w <- weights_list[[d]]
    if (!is.numeric(w) || is.complex(w) || !is.null(dim(w)) || any(!is.finite(w))) {
      stop("rstrat_write_weights: non-finite or non-numeric weights at ", d)
    }
    if (length(w) > 0L && (is.null(names(w)) || anyNA(names(w)) ||
        any(!nzchar(trimws(names(w)))) || anyDuplicated(names(w)))) {
      stop("rstrat_write_weights: ticker keys must be non-empty and unique at ", d)
    }
  }
  dir.create(dirname(out_path), recursive = TRUE, showWarnings = FALSE)
  con <- file(out_path, open = "w")
  on.exit(close(con))
  for (d in names(weights_list)) {
    w <- weights_list[[d]]
    # A named empty list is {}, whereas as.list(numeric(0)) is [] in jsonlite.
    book <- if (length(w) == 0L) stats::setNames(list(), character(0)) else as.list(w)
    writeLines(jsonlite::toJSON(
      list(date = d, weights = book),
      auto_unbox = TRUE, digits = NA
    ), con)
  }
  invisible(out_path)
}

# Halt-gap guard for daily returns: a return spanning more than this many
# CALENDAR days between consecutive available rows (weekend=3, long weekend=4)
# is a multi-day gap return (halt / missing rows / rows dropped by the sanity
# filter) masquerading as a 1-day move — the classic short-horizon-reversal
# Sharpe inflator (review finding, 2026-07-18). Such returns are DROPPED, not
# spliced into the daily series.
GAP_MAX_CAL_DAYS <- 5L

# Point-in-time per-ticker daily returns: (date, ret), ascending, PIT via
# rstrat_load_prices (date <= as_of), gap-guarded per GAP_MAX_CAL_DAYS. This is
# THE single source for daily return series — strategies must not hand-roll
# diff(close)/head(close,-1) (each copy re-derives the splice bug independently).
#
# Why DROP the gapped row rather than keep it as NA (panel question, 2026-07-21):
# for every union-aligned consumer the two are identical (the matrix cell is NA
# either way); for intersect-aligned consumers an NA row would poison the
# complete-rectangle invariant (dcc's stopifnot) whereas dropping correctly
# removes the date from the common axis. No consumer runs positional windows
# over the raw return FRAME, so no window silently "stitches" across the seam
# at the frame level. The reopen move itself is deliberately excluded from
# realization: booking a multi-day halt move as 1-day P&L is the exact artifact
# the guard exists to kill, and no PIT strategy could have traded into it.
rstrat_load_returns <- function(data_dir, ticker, as_of, max_gap_days = GAP_MAX_CAL_DAYS) {
  px <- rstrat_load_prices(data_dir, ticker, as_of)
  if (is.null(px) || nrow(px) < 2L) return(NULL)
  ret <- diff(px$close) / head(px$close, -1)
  gap <- as.numeric(diff(px$date))
  keep <- is.finite(ret) & gap <= max_gap_days
  d <- data.frame(date = px$date[-1], ret = ret)[keep, , drop = FALSE]
  if (nrow(d) == 0L) return(NULL)
  d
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
    d <- rstrat_load_returns(data_dir, t, as_of)   # PIT + halt-gap guarded
    if (is.null(d)) next
    rets[[t]] <- d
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

# Aligned [date x ticker] panel — the wide-matrix scaffold every cross-sectional
# strategy previously hand-rolled (~13 divergent copies; review 2026-07-18).
#   value: "ret"  -> daily returns (PIT + halt-gap guarded), row dated at the
#                    return's REALIZATION date (the only supported convention);
#          "logp" -> log close levels (PIT; gap guard N/A to levels — diffs are
#                    the caller's own business on the aligned axis).
#   align: "union"     -> all dates any name has; missing cells NA;
#          "intersect" -> only dates EVERY name has (complete rectangle).
# Returns list(dates, mat, frames) or NULL when < min_names usable names.
# NOTE for align="intersect" + value="ret": a gap-dropped return removes that
# date from the name's frame, so the intersection drops the date for ALL names.
rstrat_panel <- function(data_dir, as_of, value = c("ret", "logp"),
                         align = c("union", "intersect"), min_names = 2L,
                         max_gap_days = GAP_MAX_CAL_DAYS) {
  value <- match.arg(value)
  align <- match.arg(align)
  frames <- list()
  for (tk in rstrat_universe(data_dir)) {
    if (value == "ret") {
      d <- rstrat_load_returns(data_dir, tk, as_of, max_gap_days = max_gap_days)
      if (is.null(d)) next
      frames[[tk]] <- d
    } else {
      px <- rstrat_load_prices(data_dir, tk, as_of)
      if (is.null(px) || nrow(px) < 2L) next
      frames[[tk]] <- data.frame(date = px$date, val = log(px$close))
    }
  }
  if (length(frames) < min_names) return(NULL)
  aligned <- rstrat_align(frames, align)
  if (is.null(aligned)) return(NULL)
  c(aligned, list(frames = frames))
}

# Align a named list of per-ticker frames (each with $date + one value column)
# into a [date x ticker] matrix. Split out of rstrat_panel so the PIT-capped
# strategies can load frames -> rstrat_cap_by_history -> align the capped set.
rstrat_align <- function(frames, align = c("union", "intersect")) {
  align <- match.arg(align)
  dts <- lapply(frames, function(d) d$date)
  dates <- if (align == "union") {
    sort(unique(do.call(c, dts)))
  } else {
    sort(as.Date(Reduce(intersect, lapply(dts, as.character))))
  }
  if (length(dates) < 2L) return(NULL)
  mat <- matrix(NA_real_, length(dates), length(frames),
                dimnames = list(as.character(dates), names(frames)))
  key <- as.character(dates)
  for (tk in names(frames)) {
    d <- frames[[tk]]
    stopifnot(ncol(d) == 2L)               # frames are (date, value) by contract
    if (anyDuplicated(d$date)) {
      # Duplicate rowname assignment would silently keep the LAST row — corrupt
      # data must fail loudly, not win quietly (panel review, 2026-07-21).
      stop("rstrat_align: duplicate dates in frame '", tk, "'")
    }
    d <- d[as.character(d$date) %in% key, , drop = FALSE]  # gap-safe assignment
    mat[as.character(d$date), tk] <- d[[2L]]
  }
  list(dates = dates, mat = mat)
}

# Direct-parquet OHLCV loader — the PIT boundary for strategies needing more
# than close (rstrat_load_prices is close-only). Previously copy-pasted in 4
# files with DRIFTED sanity filters (review 2026-07-18); this is now the single
# place the date<=as_of cut + bar-sanity contract lives. An unreadable/corrupt
# file returns NULL (per-name skip) — one bad file must not kill the universe.
#
# `vwap` (wave-2 P1 T17): surfaced the same way as `volume` — defaulted to
# NA_real_ when the column is absent from the parquet, NOT required, and NOT
# subject to any additional bar-sanity filter here (finiteness passthrough
# only): the `ok` gate below is OHLC-only, so a row with a non-finite or
# non-positive vwap still passes as long as its open/high/low/close are sane.
# Any vwap coverage/positivity requirement is the CALLER's business (e.g.
# `vwap_pressure.R`'s own coverage guard), not this shared loader's. Existing
# callers that ignore the extra column (everything before T17) are unaffected.
rstrat_load_ohlcv <- function(data_dir, ticker, as_of, require_hl = TRUE) {
  path <- file.path(data_dir, paste0(ticker, ".parquet"))
  if (!file.exists(path)) return(NULL)
  df <- tryCatch(as.data.frame(read_parquet(path)), error = function(e) NULL)
  need <- c("date", "open", "high", "low", "close")
  if (is.null(df) || !all(need %in% names(df))) return(NULL)
  df$date <- as.Date(df$date)
  if (!is.null(as_of)) df <- df[df$date <= as.Date(as_of), ]
  if (!("volume" %in% names(df))) df$volume <- NA_real_
  if (!("vwap" %in% names(df))) df$vwap <- NA_real_
  df <- df[order(df$date), c("date", "open", "high", "low", "close", "volume", "vwap")]
  ok <- is.finite(df$open) & df$open > 0 & is.finite(df$high) & df$high > 0 &
    is.finite(df$low) & df$low > 0 & is.finite(df$close) & df$close > 0
  if (require_hl) ok <- ok & df$high >= df$low
  df <- df[ok, , drop = FALSE]
  if (nrow(df) == 0L) return(NULL)
  df
}

# Dollar-neutral, gross-normalized book weights from a raw signal vector:
# demean (sum w = 0) then scale to sum|w| = 1. Names preserved; non-finite
# entries dropped. NULL when fewer than 2 finite names or a degenerate gross —
# the caller goes flat. Previously ~6 drifted copies (review 2026-07-18).
rstrat_neutralize_weights <- function(raw) {
  # FULL-LENGTH return (panel review, 2026-07-21): non-finite entries become 0
  # weight instead of being dropped, so the output always aligns positionally
  # with the input — a shortened vector invited silent recycling misalignment
  # in future callers (`w * returns` with mismatched lengths). For callers that
  # pass an already-masked all-finite vector (all current ones), the output is
  # byte-identical to the old drop version.
  m <- is.finite(raw)
  if (sum(m) < 2L) return(NULL)
  w <- raw
  w[!m] <- 0
  w[m] <- w[m] - mean(w[m])
  g <- sum(abs(w[m]))
  if (!is.finite(g) || g <= 0) return(NULL)
  w / g
}

# Shared timing-sleeve book/return path (panel-mandated, wave-2 P1 T4 — closes
# the index-decomposition break): turns a scalar exposure signal w[t] (e.g. a
# vol-target or trend-timing overlay, keyed by DECISION date t as a character
# string) into a PIT per-name equal-weight book and its realized returns, using
# the CALLER'S OWN `rstrat_panel` result as the sole return source. Timing
# sleeves (T5-T9, T13) must call this instead of reconciling against
# `rstrat_market_index` — the index applies its own per-date coverage floor
# (rstrat_market_index's min_names), so its constituent set at t can differ
# from the sleeve's own panel, breaking the Σw·r == return reconciliation
# invariant. `rstrat_market_index` remains a valid SIGNAL input (momentum/vol
# estimation) — it must never be the return source.
#
# panel: an rstrat_panel(..., value = "ret") result: list(dates, mat, frames).
# w:     a named numeric vector (or list) of scalar exposures keyed by
#        as.character(decision date); a date absent from `w`, or present with
#        an NA/non-finite/zero value, is treated as "no exposure" (see below).
#        w[t] is the exposure HELD OVER t -> t+1 (earned on t+1's return).
#
# For each decision date t = panel$dates[i] (i = 1..length(dates)-1; the LAST
# panel date is never a decision date — there is no t+1 realization for it):
#   - constituent set S_t = names with a FINITE return AT t in panel$mat (PIT:
#     day t's own return is fully realized by day t's close, i.e. known before
#     trading into t+1 — the same membership rule as reference_xsec_reversal.R)
#   - N_t = |S_t|; w_i[t] = w[t] / N_t for every i in S_t (equal split)
#   - return[t+1] = Σ_i w_i[t] · r_i[t+1], read from the SAME panel$mat row
#     t+1, with a name missing its t+1 bar realizing 0 (reference-sleeve
#     convention: carry flat, never re-select)
# A decision date with w[t] absent/NA/non-finite/zero, or with an empty S_t,
# emits an EMPTY book at t (weights_list[[t]] is a zero-length named vector)
# and realizes exactly 0 at t+1 — a valid flat day, not a skipped one, so a
# full-length exposure signal that occasionally goes to 0 produces a
# continuous, gap-free return series.
#
# Membership asymmetry (documented for reproducibility): a name finite at t
# but missing t+1 realizes 0; a name missing at t but newly finite at t+1 is
# NOT in the t book — standard reference-sleeve convention.
#
# Output: list(dates=, returns=, weights_list=). dates/returns are
# REALIZATION-dated (t+1) and length-matched, ready for rstrat_write_returns;
# weights_list is keyed by DECISION date (t) and ready for rstrat_write_weights
# directly — this is the ONE shared book/return path, not a per-sleeve copy.
rstrat_scaled_ew_book <- function(panel, w) {
  stopifnot(is.matrix(panel$mat), length(panel$dates) == nrow(panel$mat))
  all_dates <- panel$dates
  mat <- panel$mat
  n <- length(all_dates)
  key <- as.character(all_dates)
  w_names <- names(w)
  if (length(w) > 0L && is.null(w_names)) {
    stop("rstrat_scaled_ew_book: w must be a NAMED vector/list keyed by as.character(decision date) — an unnamed w would silently produce an all-flat book")
  }

  returns <- rep(NA_real_, n)
  weights_list <- list()

  if (n < 2L) {
    return(list(dates = all_dates[0], returns = numeric(0), weights_list = weights_list))
  }

  for (i in seq_len(n - 1L)) {
    d_t <- key[i]
    # Safe named lookup: match() (not `[[`) so an absent date returns NA
    # rather than erroring, for either a named vector or a named list.
    wi <- match(d_t, w_names)
    wt <- if (is.na(wi)) NA_real_ else suppressWarnings(as.numeric(w[[wi]]))
    if (length(wt) != 1L) wt <- NA_real_  # a length-0/multi element from a list w must not crash the loop mid-panel

    cur <- mat[i, ]
    ok <- is.finite(cur)
    n_t <- sum(ok)

    if (is.na(wt) || !is.finite(wt) || wt == 0 || n_t == 0L) {
      weights_list[[d_t]] <- stats::setNames(numeric(0), character(0))
      returns[i + 1L] <- 0
      next
    }

    w_i <- stats::setNames(rep(wt / n_t, n_t), names(cur)[ok])
    weights_list[[d_t]] <- w_i

    nxt <- mat[i + 1L, ]
    realized <- nxt[ok]
    realized[!is.finite(realized)] <- 0  # missing t+1 bar: carry flat, realize 0
    returns[i + 1L] <- sum(w_i * realized)
  }

  valid <- is.finite(returns)
  list(dates = all_dates[valid], returns = returns[valid], weights_list = weights_list)
}

# Garman-Klass single-bar variance from OHLC (all > 0, high >= low — enforced
# upstream by rstrat_load_ohlcv). Previously duplicated verbatim in two files.
rstrat_gk_var <- function(o, h, l, c) {
  0.5 * (log(h / l))^2 - (2 * log(2) - 1) * (log(c / o))^2
}

# Parkinson single-bar variance from the high/low range. Unlike rstrat_gk_var
# (which trusts rstrat_load_ohlcv's upstream bar-sanity filter), the range-vol
# helpers below carry their OWN bar-sanity guard: NA on non-positive/non-finite
# inputs, never stop() — a single corrupt bar in a rolling window must not
# crash the sleeve, only NA that bar's estimate (wave-2 P1 T4 convention).
rstrat_parkinson_var <- function(h, l) {
  bad <- !(is.finite(h) & h > 0 & is.finite(l) & l > 0)
  v <- suppressWarnings((log(h / l))^2 / (4 * log(2)))
  v[bad] <- NA_real_
  v
}

# Rogers-Satchell single-bar variance from OHLC. Drift-aware (unlike Parkinson):
# non-zero for a trending bar even absent range info beyond H/L. Same
# bar-sanity convention as rstrat_parkinson_var.
rstrat_rs_var <- function(o, h, l, c) {
  bad <- !(is.finite(o) & o > 0 & is.finite(h) & h > 0 &
             is.finite(l) & l > 0 & is.finite(c) & c > 0)
  v <- suppressWarnings(log(h / c) * log(h / o) + log(l / c) * log(l / o))
  v[bad] <- NA_real_
  v
}

# Yang-Zhang rolling variance over aligned o/h/l/c/c_prev vectors (c_prev[i] is
# the PRIOR bar's close, i.e. c_prev[i] == c[i-1] for a contiguous series —
# callers pass it explicitly rather than this helper re-deriving it, so a
# caller with its own gap-guarded return series controls what "prior" means).
# Composition (Yang & Zhang (2000)'s n-DEPENDENT optimal weight, computed
# per rolling window length — corrected 2026-07-24 panel review; a prior
# revision here hard-coded k=0.34 and mislabeled it "the large-n limit of
# k*", but 0.34 is the FORMULA'S NUMERATOR, not the limit:
#   k* = 0.34 / (1.34 + (n+1)/(n-1))
# As n -> infinity, (n+1)/(n-1) -> 1, so k* -> 0.34/2.34 ~= 0.1453 — NOT
# 0.34. At n=21 (every current caller's window length), k* ~= 0.139. The old
# fixed k=0.34 therefore over-weighted sigma_c^2 by roughly 0.34/0.139 ~= 2.4x
# relative to the paper's own optimum at that window length. `k = NULL` (the
# new default) computes k* from n exactly as above; a caller may still pass a
# fixed k explicitly (e.g. to reproduce a specific published parametrization
# or an old backtest) and this function will use it as given, unweighted):
#   sigma_YZ^2 = sigma_o^2 + k*sigma_c^2 + (1-k)*sigma_rs^2
# where, over each rolling window of length n ending at index i:
#   sigma_o^2  = sample variance (var(), n-1 divisor) of the overnight
#                log-returns  o_j = log(open_j / c_prev_j)
#   sigma_c^2  = sample variance of the open-to-close log-returns
#                c_j = log(close_j / open_j)
#   sigma_rs^2 = mean single-bar Rogers-Satchell variance (rstrat_rs_var) over
#                the window
# Result index i covers bars (i-n+1):i (the standard "window ending at i"
# convention, matching every other rolling estimator in this file — the
# caller's own PIT offset, e.g. "window ends t-1", is applied by indexing this
# output, not by this function). NA for i < n (insufficient history) and for
# any window containing an invalid bar (non-finite/non-positive o/h/l/c/c_prev)
# — one bad bar poisons its window rather than silently shrinking the sample.
rstrat_yz_var <- function(o, h, l, c, c_prev, n, k = NULL) {
  m <- length(o)
  stopifnot(length(h) == m, length(l) == m, length(c) == m, length(c_prev) == m)
  out <- rep(NA_real_, m)
  if (n < 2L || m < n) return(out)
  if (is.null(k)) k <- 0.34 / (1.34 + (n + 1) / (n - 1))

  bad <- !(is.finite(o) & o > 0 & is.finite(h) & h > 0 & is.finite(l) & l > 0 &
             is.finite(c) & c > 0 & is.finite(c_prev) & c_prev > 0)
  overnight <- suppressWarnings(log(o / c_prev))
  oc <- suppressWarnings(log(c / o))
  rs <- rstrat_rs_var(o, h, l, c)
  overnight[bad] <- NA_real_
  oc[bad] <- NA_real_
  rs[bad] <- NA_real_

  for (i in n:m) {
    w <- (i - n + 1L):i
    if (anyNA(overnight[w]) || anyNA(oc[w]) || anyNA(rs[w])) next
    sigma_o2 <- var(overnight[w])
    sigma_c2 <- var(oc[w])
    sigma_rs2 <- mean(rs[w])
    out[i] <- sigma_o2 + k * sigma_c2 + (1 - k) * sigma_rs2
  }
  out
}

# Marchenko-Pastur upper support edge for a unit-variance correlation matrix
# with aspect ratio q = n_names/n_obs. Uses RMTstat::qmp (the reference
# implementation) when installed; the analytic (1+sqrt(q))^2 is the SAME
# mathematical bound (exact support edge), not a different estimator, so the
# fallback is not a silent model substitution. Previously two drifted copies.
rstrat_mp_edge <- function(n_names, n_obs) {
  edge <- NA_real_
  if (requireNamespace("RMTstat", quietly = TRUE)) {
    edge <- tryCatch(RMTstat::qmp(1, ndf = n_obs, pdim = n_names, var = 1),
                     error = function(e) NA_real_)
  }
  if (!is.finite(edge) || edge <= 0) edge <- (1 + sqrt(n_names / n_obs))^2
  edge
}

# Discrete-OU / AR(1) fit on a level series x (moment estimators; n-2 residual
# variance convention). Returns NULL unless 0 < b < 1 with finite, positive
# equilibrium sigma — i.e. a trustworthy mean-reverting fit. Previously two
# drifted copies (lm-based vs moment-based) with different variance conventions.
rstrat_fit_ar1 <- function(x) {
  n <- length(x)
  if (n < 3L || any(!is.finite(x))) return(NULL)
  x0 <- x[-n]
  x1 <- x[-1]
  mx0 <- mean(x0)
  vx0 <- mean((x0 - mx0)^2)
  if (!is.finite(vx0) || vx0 <= 0) return(NULL)
  b <- mean((x0 - mx0) * (x1 - mean(x1))) / vx0
  if (!is.finite(b) || b <= 0 || b >= 1) return(NULL)
  a <- mean(x1) - b * mx0
  zeta <- x1 - (a + b * x0)
  var_zeta <- sum(zeta^2) / (length(zeta) - 2L)
  if (!is.finite(var_zeta) || var_zeta <= 0) return(NULL)
  sigma_eq <- sqrt(var_zeta / (1 - b^2))
  if (!is.finite(sigma_eq) || sigma_eq <= 0) return(NULL)
  list(
    b = b,
    mu = a / (1 - b),
    sigma_eq = sigma_eq,
    kappa_ann = -log(b) * 252,
    halflife_days = log(2) / -log(b)
  )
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
