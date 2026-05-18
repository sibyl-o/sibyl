# gmk investigation — 2026-05-17

## Part 1: OCaml drift verdict

**Conclusion: legitimate new feature work. PR it back to origin, don't discard.**

The 396-line drift is a single coherent feature: replace the OCaml festina-write CLI's coarse median-strike spot-price approximation with real Alpaca quotes piped over IPC from a new Python service.

### What it adds

| File | LOC | What it does |
|---|---|---|
| `scripts/spot_prices_service.py` | 5.8KB | **gmk-only Python service** (not in origin). Polls Alpaca free-tier equity quotes, writes `${IPC_BASE_DIR}/spot_prices.json`. |
| `ocaml/lib/ipc/bridge.ml` | +35 | New `read_spot_prices` returns `(ticker, price) list`. Silent-empty when file missing. |
| `ocaml/bin/main.ml` | +29 | `festina-write` consumes real spots; per-ticker fallback to old median-strike when ticker absent from feed. Logs the fallback count. |
| `ocaml/lib/trading/live_surface.ml` | +184 | New `effective_iv` does Black-Scholes Newton-Raphson IV inversion from mid bid-ask when chain has no published IV (the Alpaca free-tier case — Greeks are tier-gated at $99/mo OPRA). |

### Why it matters

The shipped PRs #160 + #162 (`festina-write` CLI + writers) use `approximate_spot_from_chain`, which is documented as "coarse proxy" and "silently drops tickers whose spot looks broken." On gmk this got upgraded to real quotes — measurably better Festina surface calibration.

### Recommended path

1. **Copy gmk-local files back to a feature branch.** Files: `scripts/spot_prices_service.py` (new), 3 OCaml file edits. **Do NOT** push `models/registry.json` (operator state — diverges intentionally on gmk).
2. **Open PR** "feat(ocaml+ipc): real-spot feed for festina-write surface calibration". This adds the real-quote path; the median-strike fallback stays as a degradation mode.
3. **Add systemd unit** for the spot-prices service if it isn't running under one already on gmk (would need to check `~/.config/systemd/user/spot-prices*.service`).

Drift patch saved at `.claude/handoff/2026-05-17/gmk-ocaml-drift.patch` (582 lines, 21KB).

---

## Part 2: Cross-language dependency audit on gmk

### Python (prod extra) — ✅ ALL OK

All 19 spot-checked imports succeed: anthropic, ib_async, public_api_sdk (publicdotcom-py wheel), psycopg2, duckdb, xgboost, lightgbm, catboost, shap, hmmlearn, torch, transformers, prefect, fastapi, uvicorn, prometheus_client, grpc, pybaseball, faiss + sentence_transformers (rag).

### R (sibyl-imported packages) — ❌ 6 of 13 MISSING

| Package | Status | Used by | Impact when missing |
|---|---|---|---|
| `arrow` | ✅ 23.0.1.1 | (general) | — |
| `baseballr` | **❌ MISSING** | `src/sibyl/domains/mlb/ingestion/*.R` | **MLB R ingestion broken** — boxscores/batting/pitching all crash on `library(baseballr)` |
| `brms` | **❌ MISSING** | Bayesian Stan workflows | Bayesian model fitting via brms formula syntax fails |
| `cmdstanr` | ✅ 0.9.0.9000 | Stan workflows | — (the cmdstanr/rstan compile backend works) |
| `DBI` | ✅ 1.3.0 | PG inserts | — |
| `dplyr` | **❌ MISSING** | almost every R script | **Tidyverse foundation gone — most ingestion R scripts crash** |
| `jsonlite` | ✅ 2.0.0 | (general) | — |
| `loo` | **❌ MISSING** | Bayesian model comparison | LOO-CV silently unavailable |
| `nflfastR` | **❌ MISSING** | `src/sibyl/domains/nfl/ingestion/*.R` (PBP-level) | **NFL play-by-play ingestion broken** — `ingest_pbp.R` crashes |
| `nflreadr` | ✅ 1.5.0 | NFL schedules + rosters | — |
| `posterior` | ✅ 1.6.1 | Stan posterior draws | — |
| `RPostgres` | ✅ 1.4.10 | PG writes | — |
| `tidyverse` | **❌ MISSING** | data ingestion meta-pkg | the umbrella that brings in dplyr/tidyr/readr — its absence is why dplyr is gone too |

**The cmdstanr the operator thought was missing today is actually installed**. What's almost certainly producing the failure is `brms` (the model-building layer that runs on top of cmdstanr) or `dplyr` (tidyverse foundation).

### OCaml — ✅ ALL OK

All 20 deps declared in `ocaml/dune-project` are installed in the opam switch (146 total opam packages).

### Remediation

One-shot script at `scripts/install_gmk_r_deps.sh` installs the 6 missing R packages. **Heavy — `brms` pulls in stan model templates so allow ~10 min compile.** Run with `ssh gmk bash -s < scripts/install_gmk_r_deps.sh` from Mac, or copy + run on gmk directly.

### Why this drifted

Likely cause: `renv` lockfile recorded packages that the underlying R install lost (after an R version upgrade, OS update, or `apt autoremove` that pruned a system lib). The cmdstanr-vs-brms split suggests partial reinstall — cmdstanr was kept because it's the active backend, but `tidyverse` (which depends on a long chain of system libs like libxml2, libssl, libfontconfig, libharfbuzz) probably failed to rebuild silently.

Audit-check follow-up: consider extending `src/sibyl/auditing/checks/` with `r_deps.py` that probes the 13 packages on each `sibyl audit pipeline` run. Mirrors the python-deps approach.
