#!/usr/bin/env Rscript
# Persistent R statistical-service worker (ADR-008).
#
# Reads one JSON request per line on stdin, writes one JSON response per line on
# stdout, loops until EOF. Symmetric with the OCaml `sibyl-dx serve` daemon
# (ADR-007). Pays the library() cost once, so the Python RBridge client gets
# warm calls instead of ~2-3s Rscript startup per call.
#
# Protocol:
#   request : {"id": <any>, "method": "<name>", "params": {...}}
#   response: {"id": <same>, "result": {...}} | {"id": <same>, "error": "<msg>"}
#
# CONTRACT: stdout is reserved for exactly one JSON object per line. ALL package
# chatter / warnings / messages go to stderr. A malformed or failing request
# returns an error response and MUST NOT kill the loop.

# Resolve required packages whether or not renv is restored: renv (prod) sets
# .libPaths to its library; a dev checkout without `renv::restore()` falls back
# to the user library. evd + jsonlite are pinned in renv.lock either way.
local({
  ul <- Sys.getenv("R_LIBS_USER", unset = "")
  if (nzchar(ul)) {
    for (p in strsplit(ul, .Platform$path.sep, fixed = TRUE)[[1]]) {
      if (dir.exists(p)) .libPaths(c(.libPaths(), p))
    }
  }
})

suppressMessages(suppressWarnings({
  library(jsonlite)
  library(evd)
}))

# One JSON object per stdout line; flush so the Python reader unblocks.
respond <- function(obj) {
  cat(jsonlite::toJSON(obj, auto_unbox = TRUE, na = "null", digits = 12), "\n", sep = "")
  flush(stdout())
}

METHODS <- c("ping", "fit_evt")

handle_ping <- function(params) {
  list(
    pong = TRUE,
    methods = METHODS,
    evd_version = as.character(utils::packageVersion("evd"))
  )
}

# EVT tail risk via Peaks-Over-Threshold GPD (McNeil-Frey). Returns the tail
# shape's confidence interval, which scipy.stats.genpareto.fit cannot readily
# give. `losses` are positive loss magnitudes.
handle_fit_evt <- function(params) {
  losses <- as.numeric(params$losses)
  losses <- losses[is.finite(losses)]
  if (length(losses) < 30L) stop("need >= 30 finite loss observations")

  q <- if (!is.null(params$quantile)) as.numeric(params$quantile) else 0.95
  tq <- if (!is.null(params$threshold_quantile)) as.numeric(params$threshold_quantile) else 0.90
  if (q <= 0 || q >= 1) stop("quantile must be in (0, 1)")
  if (tq <= 0 || tq >= 1) stop("threshold_quantile must be in (0, 1)")

  n <- length(losses)
  u <- as.numeric(stats::quantile(losses, probs = tq, names = FALSE, type = 7L))
  n_exc <- sum(losses > u)
  if (n_exc < 10L) stop(sprintf("too few exceedances (%d) over threshold", n_exc))

  fit <- evd::fpot(losses, threshold = u, model = "gpd", std.err = TRUE)
  scale <- as.numeric(fit$estimate["scale"])
  shape <- as.numeric(fit$estimate["shape"])
  shape_se <- tryCatch(as.numeric(fit$std.err["shape"]), error = function(e) NA_real_)

  # POT VaR / ES (Expected Shortfall = CVaR). McNeil, Frey & Embrechts (2015).
  ratio <- (n / n_exc) * (1 - q)
  if (abs(shape) < 1e-6) {
    var_q <- u + scale * (-log(ratio)) # xi -> 0 limit (exponential tail)
  } else {
    var_q <- u + (scale / shape) * (ratio^(-shape) - 1)
  }
  # ES has a finite mean only for shape < 1.
  cvar_q <- if (shape < 1) {
    var_q / (1 - shape) + (scale - shape * u) / (1 - shape)
  } else {
    NA_real_
  }

  list(
    shape = shape,
    scale = scale,
    threshold = u,
    quantile = q,
    var = var_q,
    cvar = cvar_q,
    shape_se = shape_se,
    shape_ci_lo = if (is.finite(shape_se)) shape - 1.96 * shape_se else NA_real_,
    shape_ci_hi = if (is.finite(shape_se)) shape + 1.96 * shape_se else NA_real_,
    n = n,
    n_exceedances = n_exc
  )
}

dispatch <- function(method, params) {
  switch(method,
    ping = handle_ping(params),
    fit_evt = handle_fit_evt(params),
    stop(sprintf("unknown method: %s", method))
  )
}

con <- file("stdin", open = "r")
repeat {
  line <- readLines(con, n = 1L, warn = FALSE)
  if (length(line) == 0L) break # EOF -> clean shutdown
  line <- trimws(line)
  if (!nzchar(line)) next

  out <- tryCatch(
    {
      req <- jsonlite::fromJSON(line, simplifyVector = TRUE)
      id <- if (!is.null(req$id)) req$id else NA
      method <- req$method
      params <- if (!is.null(req$params)) req$params else list()
      if (is.null(method)) {
        list(id = id, error = "missing 'method'")
      } else {
        tryCatch(
          list(id = id, result = dispatch(method, params)),
          error = function(e) list(id = id, error = conditionMessage(e))
        )
      }
    },
    error = function(e) list(id = NA, error = paste0("invalid request: ", conditionMessage(e)))
  )
  respond(out)
}
