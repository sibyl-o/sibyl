#!/usr/bin/env Rscript

# Strict reference target generator. Python prepares the causal panel and owns
# all execution/accounting; this file only maps known returns to target weights.

args <- commandArgs(trailingOnly = TRUE)
value_after <- function(flag) {
  pos <- match(flag, args)
  if (is.na(pos) || pos == length(args)) stop(sprintf("missing %s", flag))
  args[[pos + 1L]]
}

panel_path <- value_after("--panel")
out_path <- value_after("--out")
if (!requireNamespace("jsonlite", quietly = TRUE)) stop("jsonlite is required")

panel <- jsonlite::fromJSON(panel_path, simplifyVector = FALSE)
if (!identical(panel$schema_version, 1L)) stop("panel schema_version must be 1")

# Pin all three RNG components. The seed below depends only on the protocol
# seed and decision-session label, never loop position or run as-of.
RNGkind(kind = "Mersenne-Twister", normal.kind = "Inversion", sample.kind = "Rejection")

empty_book <- function() setNames(list(), character())
named_book <- function(ids, values) as.list(stats::setNames(as.numeric(values), ids))
decimal_mod <- function(value, modulus) {
  text <- as.character(value)
  negative <- startsWith(text, "-")
  digits <- strsplit(sub("^-", "", text), "", fixed = TRUE)[[1L]]
  if (length(digits) == 0L || any(!digits %in% as.character(0:9))) {
    stop("seed must be a base-10 integer")
  }
  answer <- 0
  for (digit in digits) answer <- (answer * 10 + as.integer(digit)) %% modulus
  if (negative) answer <- (-answer) %% modulus
  answer
}
day_seed <- function(seed, day) {
  day_number <- as.integer(as.Date(day))
  as.integer((decimal_mod(seed, 2147483646) +
    (as.double(day_number) %% 2147483646)) %% 2147483646 + 1)
}

decisions <- lapply(panel$rows, function(row) {
  ids <- unlist(row$eligible_ids, use.names = FALSE)
  values <- unlist(row$returns, use.names = FALSE)
  if (length(ids) != length(values)) stop("eligible_ids/returns length mismatch")
  if (any(!is.finite(values))) stop("nonfinite reference features")

  if (identical(panel$strategy, "reference_equal_weight")) {
    strategy_values <- rep(1 / length(ids), length(ids))
  } else if (identical(panel$strategy, "reference_xsec_reversal")) {
    centered <- values - mean(values)
    if (any(!is.finite(centered))) stop("nonfinite centered reference features")
    gross <- sum(abs(centered))
    if (!is.finite(gross)) stop("nonfinite reference gross")
    if (gross == 0) {
      strategy_values <- numeric()
    } else {
      strategy_values <- -centered / gross
    }
  } else {
    stop("unknown reference strategy")
  }

  if (any(!is.finite(strategy_values))) stop("nonfinite reference weights")
  if (length(strategy_values) == 0L) {
    strategy <- empty_book()
    control <- empty_book()
  } else {
    strategy <- named_book(ids, strategy_values)
    set.seed(day_seed(panel$seed, row$date))
    control <- named_book(ids, strategy_values[sample.int(length(ids))])
  }
  list(date = row$date, strategy = strategy, control = control)
})

output <- list(
  schema_version = 1L,
  runtime_versions = list(
    R = paste(R.version$major, R.version$minor, sep = "."),
    jsonlite = as.character(utils::packageVersion("jsonlite")),
    rng = paste(RNGkind(), collapse = "/")
  ),
  decisions = decisions
)
jsonlite::write_json(
  output,
  path = out_path,
  auto_unbox = TRUE,
  digits = 17,
  null = "null",
  pretty = FALSE
)
