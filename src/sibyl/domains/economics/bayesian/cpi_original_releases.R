# Data preparation only. Source validation is shared with Python settlement so
# a label, revised index, or changed source body cannot become an original print.

CPI_MOM_TARGET <- "us_cpi_u_sa_mom_pct_reported_1dp_v1"

load_cpi_original_releases <- function(path) {
  if (!file.exists(path)) stop("Original CPI release dataset does not exist")
  python <- Sys.getenv("SIBYL_PYTHON", "python3")
  output <- system2(python, c("-m", "sibyl.domains.economics.data.official_releases",
                             "--validate", shQuote(normalizePath(path))), stdout = TRUE)
  status <- attr(output, "status")
  if (!is.null(status) && status != 0) stop("Original CPI source validation failed")
  rows <- jsonlite::fromJSON(paste(output, collapse = "\n"))
  if (!is.data.frame(rows) || nrow(rows) < 2) stop("Need at least two original CPI releases")
  if (any(rows$target_contract != CPI_MOM_TARGET)) stop("Incompatible CPI target")
  rows
}

prepare_cpi_targets <- function(rows) {
  required <- c("year", "month", "value", "published_at", "target_contract", "content_sha256")
  if (!all(required %in% names(rows))) stop("Missing original CPI source fields")
  if (any(rows$target_contract != CPI_MOM_TARGET) || any(!is.finite(rows$value)) ||
      any(abs(rows$value * 10 - round(rows$value * 10)) > 1e-8)) {
    stop("CPI target must be the reported one-decimal monthly percentage")
  }
  ordinal <- rows$year * 12 + rows$month
  if (anyDuplicated(ordinal)) stop("Duplicate CPI reference period")
  rows <- rows[order(ordinal), , drop = FALSE]
  ordinal <- sort(ordinal)
  prior <- match(ordinal - 1, ordinal)
  rows$prior_cpi_mom <- rows$value[prior]
  # Daily FRED covariates use the previous UTC date, not a future close on the
  # release day. Their revised-history vintages remain a research limitation.
  rows$feature_date <- as.Date(substr(rows$published_at, 1, 10), format = "%Y-%m-%d") - 1
  valid <- !is.na(prior)
  if (any(rows$published_at[prior[valid]] >= rows$published_at[valid])) {
    stop("Prior CPI release was not available before the target release")
  }
  rows[valid, , drop = FALSE]
}

# The production-data trainer uses this path. Python revalidates every retained
# response and uses the serving feature extractor; R standardizes only those fit
# rows. No current parquet, zero imputation, or incomplete-row selection is used.
load_cpi_vintage_training <- function(original_path, vintage_dir, fit_before,
                                      min_observations = 30) {
  python <- Sys.getenv("SIBYL_PYTHON", "python3")
  output <- system2(python, c("-m", "sibyl.domains.economics.historical_context",
    "--original-releases", shQuote(normalizePath(original_path, mustWork = TRUE)),
    "--vintage-dir", shQuote(normalizePath(vintage_dir, mustWork = TRUE)),
    "--fit-before", shQuote(fit_before)), stdout = TRUE)
  status <- attr(output, "status")
  if (!is.null(status) && status != 0) stop("Historical CPI input validation failed")
  data <- jsonlite::fromJSON(paste(output, collapse = "\n"), simplifyVector = FALSE)
  if (data$version != "cpi_point_vintage_training_v1" ||
      data$target_contract != CPI_MOM_TARGET || data$feature_vintage != "fred_point_vintage_v1") {
    stop("Unsupported historical CPI input contract")
  }
  names <- unlist(data$feature_names, use.names = FALSE)
  X <- do.call(rbind, lapply(data$rows, function(row) unlist(row$features[names])))
  y <- vapply(data$rows, function(row) row$value, numeric(1))
  if (length(y) < min_observations || any(!is.finite(X)) || any(!is.finite(y))) {
    stop("Insufficient complete, validated CPI training inputs")
  }
  X_means <- colMeans(X)
  X_sds <- apply(X, 2, sd)
  X_sds[X_sds < 1e-10] <- 1.0
  y_mean <- mean(y)
  y_sd <- sd(y)
  if (y_sd < 1e-10) y_sd <- 1.0
  list(X = scale(X, center = X_means, scale = X_sds), y = (y - y_mean) / y_sd,
    N = length(y), P = length(names), X_means = X_means, X_sds = X_sds,
    y_mean = y_mean, y_sd = y_sd, target_contract = data$target_contract,
    training_provenance = data$training_provenance,
    training_release_hashes = vapply(data$rows, function(row) row$proof$outcome_release_sha256, ""),
    feature_vintage = data$feature_vintage, trained_through = data$trained_through,
    fit_before = data$fit_before, training_input_sha256 = data$input_sha256)
}
