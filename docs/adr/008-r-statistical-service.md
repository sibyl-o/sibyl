# ADR-008: R as a Statistical Service (warm worker)

**Date:** 2026-05-29
**Status:** Accepted (B1 worker + `fit_evt`/`fit_garch`/`fit_copula`/`cointegration` shipped)
**Builds on:** the R/Stan Bayesian layer, the file-IPC bridge, and ADR-007 (the
symmetric OCaml `sibyl-dx serve` daemon — same stdio JSON-RPC shape).

## Context

R is the best statistics environment available, but Sibyl uses it as a
**fire-and-forget `Rscript` subprocess** in two roles (ingestion, Bayesian
training). Two costs follow:

1. **No live statistical calls.** Each `Rscript` invocation pays ~2-3 s of
   startup (Rprofile + renv + `library()`), so R can't be called on a per-cycle
   risk path. Meanwhile Python hand-rolls statistics R does better — e.g.
   `risk/tail_risk.py` fits a GPD with `scipy.stats.genpareto`, which gives a
   point estimate of the tail-shape ξ but **no confidence interval** for it.
2. **No reuse.** Each call re-imports everything; there is no warm session.

## Decision

Promote R to a **warm, callable statistical service**: a long-lived `Rscript`
worker that speaks newline-delimited JSON-RPC over stdio — the exact shape of
the ADR-007 OCaml daemon, so the two engines are symmetric.

- **Worker** `src/sibyl/domains/_shared/r_worker.R`: reads one JSON request per
  line on stdin, dispatches on `method`, writes one JSON response per line on
  stdout, loops until EOF. All package chatter goes to **stderr** so stdout is
  reserved for responses. A bad/failing request returns an error response and
  **never kills the loop**. Pays the `library()` cost once.
- **Client** `src/sibyl/ipc/r_bridge.py` (`RBridge`): long-lived `Popen`,
  lock-serialized `request()`, `select`-bounded reads, restart-on-crash,
  fail-soft to `RWorkerError` / `RWorkerUnavailable`.
- **First method: `fit_evt`** — Peaks-Over-Threshold GPD tail risk via
  `evd::fpot` (McNeil-Frey), returning ξ (shape), β (scale), threshold, VaR,
  ES/CVaR, **and a shape confidence interval** (ξ ± 1.96·se) that the scipy path
  cannot give. `ping` is the health/discovery method.

**Fallback guarantee (load-bearing).** The R worker only ever *augments*. Every
caller keeps its pure-Python path: `risk/tail_risk.py::fit()` takes an optional
`rbridge=` and, when present, uses R's fit (+ CI); on **any** failure — worker
absent, `evd` missing, crash mid-call, malformed response — it falls through to
the existing `scipy.genpareto` path unchanged. A dead worker degrades, never
crashes. There is **no new runtime-R dependency on the critical path.**

**Dependencies.** `evd` and `jsonlite` are already pinned in `renv.lock` (no
install needed on a restored `gmk`). The worker prepends `R_LIBS_USER` to
`.libPaths()` so it also resolves them in a dev checkout where renv isn't
restored.

## Consequences

**Positive**
- Live, warm statistical calls from Python without the 2-3 s `Rscript` tax.
- EVT tail risk now ships a shape CI — material for risk sizing under model
  uncertainty.
- Symmetric with the OCaml daemon (ADR-007): two engines, one JSON-RPC shape.

**Negative / watch-items**
- A single-process worker serializes requests (fine for batch/risk cadence, not
  a hot loop). Mitigated by per-call `select` timeout + auto-restart.
- stdout framing is fragile if a package prints to stdout — the worker forces
  all chatter to stderr; future methods must keep that discipline.
- The `RBridge` integration test needs R + `evd`; it **skips** when absent, so
  on opam/R-less CI shards the worker has no automated coverage there (the
  pure-Python fallback tests always run). Documented, not silently dropped.

## Roadmap (further methods — each is one more dispatch arm + `RBridge` method)

- **`fit_garch` (rugarch) — SHIPPED.** Replaces the hand-coded GARCH(1,1)
  `scipy.optimize` MLE in `trading/garch_vol.py` with rugarch's more robust
  quasi-ML solver; `GARCHVolPredictor.fit(returns, rbridge=...)` prefers it and
  falls through to the scipy loop on any failure. The worker **lazy-loads
  rugarch** (heavy C++ dep) inside the handler so it still starts without it —
  only `fit_garch` errors, which the Python side maps to the fallback. rugarch
  is **not** on the Mac dev box or in CI, so the R method itself is verified on
  gmk after `renv::install("rugarch")`; the Python integration + fallback are
  unit-tested with a fake bridge. `ping` reports `rugarch_available`.
- **`fit_copula` (`copula`) — SHIPPED.** Fits a multivariate Student-t copula
  and returns its degrees of freedom `nu` (tail-heaviness). Wired into
  `risk/stress_scenarios.py::copula_scenarios(..., rbridge=)`: with the worker it
  draws the dependence from a multivariate-t (heavier *joint* tails — coincident
  crashes) instead of the Gaussian copula, reusing the empirical-marginal
  back-transform; on any failure it falls back to the Gaussian path (no behavior
  change without `rbridge`). Uses the `copula` package (not rvinecopulib): a
  single multivariate-t df is exactly what the scenario draw needs, and
  `fitCopula(tCopula(...))` is the canonical fit — rvinecopulib's vines give
  per-pair dfs that don't reduce to one `nu`.
- **`cointegration` (`urca`) — SHIPPED (worker + RBridge).** Engle-Granger: OLS
  hedge ratio (base `stats::lm`) + an ADF unit-root test on the residuals
  (`urca::ur.df`). No live caller yet — a `StatArbStrategy` consumer is a
  follow-on (there's no RBridge construction site in the trading path today;
  only `tail_risk` injects one).
- Both lazy-load their C++ lib inside the handler (the worker still starts
  without it), `ping` reports `copula_available` / `urca_available`, and the
  real round-trip is **gmk-verified after `renv::install` + `renv::snapshot`**
  (`copula` and `urca` are not on the Mac box and CI does not `renv::restore`).
  Mac/CI coverage is the Python integration + Gaussian fallback via fake bridges.
  The gmk activation (install all three, snapshot, verify each round-trip) is a
  one-command operator runbook: `docs/runbooks/r_worker_stats_libs.md` +
  `scripts/verify_r_worker_libs.py` (`--require rugarch,copula,urca` to gate it).
  Gmk activation 2026-06-01: rugarch/urca live + round-trip-verified; `copula`
  needs the system `libgsl-dev` (its `gsl` dep), and the first real round-trip
  caught a `handle_fit_copula` bug — `jsonlite(simplifyVector=TRUE)` delivers
  `returns_matrix` as a matrix, so the old `lapply()` flattened it element-wise;
  fixed with an `is.matrix` coercion (verified `nu` round-trips on gmk).
- ~~`sample_posterior`~~ → **landed Python-side instead (roadmap B2).** The
  Bayesian experts already hold the full posterior draws, so drift-aware
  credible intervals (`BayesianExpert.credible_interval_live`) are computed
  locally — an R round-trip would only see a summary and be less faithful. R is
  reserved here for estimators NumPy can't match, not redundant resampling.

## Verification

```bash
# Worker smoke (dev, bypassing renv):
echo '{"id":1,"method":"ping"}' | Rscript --vanilla src/sibyl/domains/_shared/r_worker.R
# RBridge + tail-risk integration (skips if R/evd absent):
uv run pytest tests/unit/ipc/test_r_bridge.py tests/unit/risk/test_tail_risk_rbridge.py -o "addopts=" -q
```
