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

METHODS <- c("ping", "fit_evt", "fit_garch", "fit_copula", "fit_cointegration")

handle_ping <- function(params) {
  list(
    pong = TRUE,
    methods = METHODS,
    evd_version = as.character(utils::packageVersion("evd")),
    # Heavy C++ libs are loaded lazily by their handlers; report presence so a
    # caller can pick the R path vs its pure-Python fallback without a failed
    # call. All default to FALSE until the operator runs renv::install on the host.
    rugarch_available = requireNamespace("rugarch", quietly = TRUE),
    copula_available = requireNamespace("copula", quietly = TRUE),
    urca_available = requireNamespace("urca", quietly = TRUE)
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

# GARCH(1,1) via rugarch (roadmap Thread C). rugarch's quasi-ML solver is more
# robust than the hand-rolled scipy.optimize loop in trading.garch_vol; this
# returns the same (omega, alpha, beta) so the Python side reuses its existing
# conditional-variance / forecast machinery. rugarch is loaded lazily (heavy
# C++ dep) so the worker still STARTS without it — only this method errors,
# which the Python caller maps to its scipy fallback.
handle_fit_garch <- function(params) {
  if (!requireNamespace("rugarch", quietly = TRUE)) {
    stop("rugarch not installed (renv::install('rugarch') on the host)")
  }
  suppressMessages(suppressWarnings(require(rugarch, quietly = TRUE)))

  r <- as.numeric(params$returns)
  r <- r[is.finite(r)]
  if (length(r) < 30L) stop("need >= 30 finite returns to fit GARCH(1,1)")

  spec <- rugarch::ugarchspec(
    variance.model = list(model = "sGARCH", garchOrder = c(1L, 1L)),
    # Zero-mean: matches trading.garch_vol's convention (it models r^2 directly,
    # no mean term), so the returned omega/alpha/beta are directly comparable.
    mean.model = list(armaOrder = c(0L, 0L), include.mean = FALSE),
    distribution.model = "norm"
  )
  fit <- tryCatch(
    rugarch::ugarchfit(spec, data = r, solver = "hybrid"),
    error = function(e) stop(sprintf("ugarchfit failed: %s", conditionMessage(e)))
  )
  cf <- rugarch::coef(fit)
  conv <- tryCatch(isTRUE(fit@fit$convergence == 0L), error = function(e) FALSE)
  ll <- tryCatch(as.numeric(rugarch::likelihood(fit)), error = function(e) NA_real_)

  list(
    omega = as.numeric(cf["omega"]),
    alpha = as.numeric(cf["alpha1"]),
    beta = as.numeric(cf["beta1"]),
    log_likelihood = ll,
    converged = conv,
    n = length(r)
  )
}

# t-copula tail dependence via the `copula` package (Thread C). Fits a
# multivariate Student-t copula on rank pseudo-observations and returns its
# degrees of freedom `nu` — the tail-heaviness knob risk/stress_scenarios.py
# uses to draw multivariate-t (heavier JOINT tails than the Gaussian copula).
# A low nu => strong tail dependence. Lazy-loaded (heavy C++ via Rcpp/Boost) so
# the worker still starts without it; Python falls back to the Gaussian copula.
# Provisioning note (G1): the `copula` package is HOST-INSTALLED on gmk, not
# pinned in renv.lock (a clean `renv::restore()` will NOT bring it back). It
# needs the system GSL: `sudo apt-get install libgsl-dev` then
# `renv::install("copula")`. ping() exposes `copula_available` so callers can
# detect the gap; when absent, stress_scenarios fail-soft to the Gaussian
# copula (no tail dependence). To make the t-copula durable, snapshot the
# host-installed version into renv.lock on gmk (the Hash must come from the
# host, so it is intentionally not hand-authored here).
handle_fit_copula <- function(params) {
  if (!requireNamespace("copula", quietly = TRUE)) {
    stop("copula not installed: apt-get install libgsl-dev && renv::install('copula') on the host")
  }
  suppressMessages(suppressWarnings(require(copula, quietly = TRUE)))
  # returns_matrix arrives via jsonlite::fromJSON(simplifyVector = TRUE), which
  # collapses a JSON [[..],[..]] into an R *matrix*. lapply() over a matrix
  # iterates ELEMENT-wise, flattening it to scalars -> rbind yields a 1-column
  # matrix -> the >= 2 assets check below wrongly fails (and the production
  # stress_scenarios t-copula path silently falls back to Gaussian). Coerce
  # robustly, handling both the simplified matrix and a list-of-rows fallback.
  rm_ <- params$returns_matrix
  m <- if (is.matrix(rm_)) {
    matrix(as.numeric(rm_), nrow = nrow(rm_), ncol = ncol(rm_))
  } else {
    do.call(rbind, lapply(rm_, as.numeric))
  } # n_obs x n_assets
  if (nrow(m) < 30L) stop("need >= 30 observations to fit a copula")
  if (ncol(m) < 2L) stop("need >= 2 assets for a copula")
  u <- copula::pobs(m) # pseudo-observations (ranks in (0,1))
  d <- ncol(m)
  fit <- copula::fitCopula(copula::tCopula(dim = d, dispstr = "un"), u, method = "itau.mpl")
  est <- fit@estimate
  nu <- as.numeric(est[length(est)]) # df is the final estimated parameter
  list(nu = nu, n = nrow(m), d = d)
}

# Engle-Granger cointegration (Thread C): OLS hedge ratio (base stats::lm) +
# an ADF unit-root test on the residuals via urca::ur.df. Cointegrated when the
# ADF statistic rejects the unit root (stat < 5% critical value). urca is
# lazy-loaded; stats::lm is base R so the hedge ratio is always computable.
handle_fit_cointegration <- function(params) {
  s1 <- as.numeric(params$series1)
  s2 <- as.numeric(params$series2)
  if (length(s1) != length(s2)) stop("series1 and series2 must be equal length")
  if (length(s1) < 50L) stop("need >= 50 observations for cointegration")
  lm_fit <- stats::lm(s1 ~ s2)
  hedge_ratio <- as.numeric(stats::coef(lm_fit)[2])
  resid <- as.numeric(stats::residuals(lm_fit))
  if (!requireNamespace("urca", quietly = TRUE)) {
    stop("urca not installed (renv::install('urca') on the host)")
  }
  suppressMessages(suppressWarnings(require(urca, quietly = TRUE)))
  adf <- urca::ur.df(resid, type = "none", selectlags = "AIC")
  adf_stat <- as.numeric(adf@teststat[1])
  crit_5 <- as.numeric(adf@cval[1, "5pct"])
  list(
    hedge_ratio = hedge_ratio,
    adf_stat = adf_stat,
    adf_crit_5pct = crit_5,
    cointegrated = adf_stat < crit_5,
    n = length(s1),
    method = "engle-granger"
  )
}

dispatch <- function(method, params) {
  switch(method,
    ping = handle_ping(params),
    fit_evt = handle_fit_evt(params),
    fit_garch = handle_fit_garch(params),
    fit_copula = handle_fit_copula(params),
    fit_cointegration = handle_fit_cointegration(params),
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
