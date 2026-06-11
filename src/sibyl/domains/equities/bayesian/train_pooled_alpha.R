#!/usr/bin/env Rscript
# Hierarchical sector-pooled alpha (brms) -- workstream-4.
#
# Fits   alpha_resid ~ 1 + (1 | sector) + (1 | sector:ticker)
# (gaussian partial pooling), shrinking noisy single-name idiosyncratic
# forward-alpha estimates toward the sector mean, and exports per-ticker
# posterior mean/sd to JSON for
# sibyl.domains.equities.pooled_alpha.PooledAlphaPosterior. Distinct from the
# macro 2-regime EquitiesBayesianExpert: this is one row per (ticker, period)
# over the cross-section, the macro model is one row per date.
#
# DOUBLE-SHRINK GUARD: the input panel's `alpha_resid` MUST be the RAW
# multi-factor residual (idiosyncratic forward return), NOT the
# industry-neutralized ranker target -- otherwise the (1|sector) term is dead
# (the panel's per-sector mean alpha would be ~0). The Python CSV emitter must
# call compute_multi_factor_residual directly.
#
# Input:  data/equities/pooled_alpha_panel.csv (cols: ticker, sector, alpha_resid)
# Output: models/equities_pooled_alpha/pooled_alpha_posterior.json
#         { "tickers": { TICKER: { "mean": <num>, "sd": <num> } }, "max_rhat": <num> }
#
# Dependencies: brms, cmdstanr (or rstan), jsonlite -- all pinned in renv.lock
# (production-proven in train_nfl.R / train_weather.R). No R at inference: the
# JSON is replayed in pure Python (ADR-008).

suppressMessages({
  library(brms)
  library(jsonlite)
})

args <- commandArgs(trailingOnly = TRUE)
input_csv  <- if (length(args) >= 1) args[1] else "data/equities/pooled_alpha_panel.csv"
output_dir <- if (length(args) >= 2) args[2] else "models/equities_pooled_alpha"

df <- read.csv(input_csv, stringsAsFactors = FALSE)
stopifnot(all(c("ticker", "sector", "alpha_resid") %in% colnames(df)))
df <- df[is.finite(df$alpha_resid), ]
df$sector <- as.factor(df$sector)
df$ticker <- as.factor(df$ticker)

# Weakly-informative priors for an idiosyncratic-alpha scale (~ +/- 0.05/period).
priors <- c(
  prior(normal(0, 0.05), class = "Intercept"),
  prior(cauchy(0, 0.05), class = "sd", group = "sector"),
  prior(cauchy(0, 0.05), class = "sd", group = "sector:ticker"),
  prior(cauchy(0, 0.05), class = "sigma")
)

fit <- brm(
  formula = alpha_resid ~ 1 + (1 | sector) + (1 | sector:ticker),
  data    = df,
  family  = gaussian(),
  prior   = priors,
  chains  = 4, iter = 2000, warmup = 1000,
  backend = "cmdstanr", refresh = 0, seed = 42
)

# Convergence gate (mirrors train_weather.R:131 -- refuse to save a bad fit).
max_rhat <- max(rhat(fit), na.rm = TRUE)
cat(sprintf("Max Rhat: %.4f (target < 1.01)\n", max_rhat))
if (max_rhat > 1.01) {
  stop(paste("Convergence failed: max Rhat =", round(max_rhat, 4)))
}

# Per-ticker pooled posterior = the fitted value on the unique (sector, ticker)
# rows (Intercept + sector RE + sector:ticker RE), summarized over draws.
uniq <- unique(df[, c("ticker", "sector")])
fit_summary <- fitted(fit, newdata = uniq, summary = TRUE, re_formula = NULL)
tickers <- list()
for (i in seq_len(nrow(uniq))) {
  t <- as.character(uniq$ticker[i])
  tickers[[t]] <- list(
    mean = unname(fit_summary[i, "Estimate"]),
    sd   = unname(fit_summary[i, "Est.Error"])
  )
}

dir.create(output_dir, showWarnings = FALSE, recursive = TRUE)
out_path <- file.path(output_dir, "pooled_alpha_posterior.json")
write_json(list(tickers = tickers, max_rhat = max_rhat),
           out_path, auto_unbox = TRUE, digits = 8)
cat(sprintf("Wrote %s (%d tickers)\n", out_path, length(tickers)))
