# R worker heavy-stats libraries (rugarch / copula / urca) — runbook

The warm R worker (`src/sibyl/domains/_shared/r_worker.R`, ADR-008) exposes three
statistical methods backed by heavy C++ R packages: `fit_garch` (rugarch),
`fit_copula` (copula), and `fit_cointegration` (urca). The worker code, the
`RBridge` wrappers, and the Python callers all shipped already — but the three
packages are **not installed on the Mac dev box or in CI** (CI does not
`renv::restore`), so the methods report unavailable and every caller stays on its
pure-Python fallback. This runbook turns them live on **gmk** (the only host with
the restored renv + the C++ toolchain) and verifies the round-trips.

It is an **operator-gated activation**: nothing in the trading path changes until
you run these steps on gmk. A missing library is a valid steady state, not a
failure — the activation only *adds* the higher-fidelity R path.

## What already ships (no code change needed)

- `src/sibyl/domains/_shared/r_worker.R` — `METHODS` includes `fit_garch` /
  `fit_copula` / `fit_cointegration`; each handler lazy-loads its package
  (`requireNamespace(...)`) so the worker still starts without it, and `ping`
  reports `rugarch_available` / `copula_available` / `urca_available`.
- `src/sibyl/ipc/r_bridge.py` — `RBridge.fit_garch` / `.fit_copula` /
  `.fit_cointegration` wrappers (30 s default timeout, 3-restart self-heal,
  fail-soft to `RWorkerError`). The worker is spawned **on demand** by `RBridge`
  — there is **no systemd daemon** to restart.
- Callers (all keep their fallback when `rbridge=` is absent or fails):
  - `trading/garch_vol.py::fit(..., rbridge=)` → rugarch quasi-ML, else the
    scipy loop.
  - `risk/stress_scenarios.py::copula_scenarios(..., rbridge=)` →
    `_fit_t_copula_via_rbridge` draws multivariate-t (heavier joint tails),
    else the Gaussian copula.
  - `risk/tail_risk.py::fit(..., rbridge=)` → `fit_evt` (evd, already installed).
  - **`fit_cointegration` has no live caller yet** — the `StatArbStrategy`
    consumer is a labelled follow-on (no `RBridge` construction site exists in
    the trading path today). Activating `urca` makes the *method* available; it
    does not change trading until that follow-on lands.
- `scripts/verify_r_worker_libs.py` — the acceptance check this runbook drives.

## Why gmk-only

rugarch and copula pull a heavy C++ closure (Boost / Eigen / LAPACK, RcppArmadillo);
urca is lighter. They are absent on the Mac box and CI runners — the Python
integration + fallback are unit-tested with a fake bridge, and the **R round-trip
is verified here, on gmk, after `renv::install` + `renv::snapshot`** (the same
gmk-staging discipline ADR-008 already records for `fit_evt`).

## Activation (run on gmk)

```bash
ssh gmk
cd /home/sibyl/sibyl
git pull                                   # pick up this runbook + the verify script

# 1. Confirm renv is restored (jsonlite/evd resolve). The worker uses renv by
#    default (.Rprofile sources renv/activate.R); SIBYL_RWORKER_VANILLA is dev-only.
Rscript -e 'cat(R.version.string, "\n"); print(renv::status())'

# 2. Install the three packages INTO the renv project library. This compiles
#    C++ — expect several minutes for rugarch/copula. Run from the repo root so
#    renv targets the project library, not the user library.
Rscript -e 'renv::install(c("rugarch", "copula", "urca"))'

# 3. Snapshot so renv.lock pins them for future restores, and sanity-check.
Rscript -e 'renv::snapshot()'
Rscript -e 'for (p in c("rugarch","copula","urca")) cat(p, as.character(requireNamespace(p, quietly=TRUE)), "\n")'
```

`renv::install` writes nothing to git; `renv::snapshot` edits `renv.lock`. Commit
it from gmk (or cherry-pick to a branch + PR — `renv.lock` is the source of truth
for what a future `renv::restore` brings back):

```bash
git add renv.lock
git commit -m "chore(renv): pin rugarch/copula/urca (Thread C R activation)"
git push        # or open a PR; do NOT leave renv.lock un-snapshotted
```

## Verify

The worker is spawned per-`RBridge`, so there is no service to restart — the next
call picks up the freshly installed packages. Run the acceptance check:

```bash
uv run python scripts/verify_r_worker_libs.py
```

Expected after a successful install (compare to the *before* state, where all
three print `available=False` and the round-trips `SKIP`):

```
ping OK  evd=...  methods=['ping', 'fit_evt', 'fit_garch', 'fit_copula', 'fit_cointegration']
  rugarch  available=True
  copula   available=True
  urca     available=True
round-trips:
  fit_garch: PASS — {'omega': ..., 'alpha': ..., 'beta': ..., 'converged': True}
  fit_copula: PASS — {'nu': ...}
  fit_cointegration: PASS — {'hedge_ratio': ~2.0, 'cointegrated': True}
```

Gate it once you intend the libraries to be live (a required-but-missing lib then
exits 1, so the step fails loudly in a deploy script):

```bash
uv run python scripts/verify_r_worker_libs.py --require rugarch,copula,urca
```

## What goes live after activation

- **GARCH:** any caller that constructs an `RBridge` and passes `rbridge=` to
  `garch_vol.fit` now gets rugarch's quasi-ML estimate instead of the scipy loop.
- **Copula tails:** `stress_scenarios.copula_scenarios(..., rbridge=rb)` draws
  multivariate-t scenarios (the fitted `nu` sets tail-heaviness) instead of the
  Gaussian copula. Same scenario count either way — only the dependence draw
  changes, so a bad fit silently reverts to Gaussian.
- **Cointegration:** the method is callable, but no production code calls it yet
  (see the follow-on note above).

## Rollback / fail-soft

There is no behavioral cutover to undo: callers only use the R path when handed an
`rbridge=` and the lib is present, and any failure falls back. To fully revert,
`renv::remove(c("rugarch","copula","urca"))` + `renv::snapshot()` (or just leave
them — the fallbacks are unchanged). If a fit ever wedges, the `RBridge` 30 s
timeout + 3-restart loop bounds it, then the caller falls back.

## Notes

- `SIBYL_RWORKER_VANILLA=1` forces `--vanilla` (skips renv, uses the user R
  library) — dev only; on gmk leave it unset so the worker uses the renv project
  library that `renv::snapshot` pins.
- `SIBYL_RSCRIPT_BIN` overrides the `Rscript` path (else first on `PATH`).
- Design + the per-method contract: `docs/adr/008-r-statistical-service.md`.
