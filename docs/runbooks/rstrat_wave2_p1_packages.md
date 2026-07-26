# R-Strategy Wave-2 Phase-1 — Package-Risk Gate (T1)

**Status:** verified 2026-07-24 · CRAN Posit-snapshot check `https://packagemanager.posit.co/cran/2026-07-23`
**Plan:** `docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md` (Task 1)
**Spec:** `docs/superpowers/specs/2026-07-23-rstrat-wave2-design.md` §4.1

## What this is

Wave-2 Phase-1 adds 12 new `r_strategies/*.R` sleeves (`VineCopula`/T12 dropped in panel
review — see plan Task 12). Seven of those sleeves need CRAN packages Sibyl has never
pinned before. This gate verifies each package is actually resolvable against the SAME
dated Posit snapshot `scripts/install_r_worker_deps.sh` pins for every other worker
dependency (`options(repos = c(CRAN = "https://packagemanager.posit.co/cran/2026-07-23"))`)
**before** any sleeve code is written against it — a package that silently isn't there
is a much worse failure mode discovered at T6-T13 implementation time than at T1 gate
time.

## Verdict table

| Package | Sleeve (task) | On snapshot? | Version | Risk notes |
|---|---|---|---|---|
| `Rssa` | `ssa_trend` (T6) | **YES** | 1.1 | `NeedsCompilation: yes`, `SystemRequirements: fftw (>=3.2)` in the CRAN DESCRIPTION — but `ssa()`'s default (non-`svd.method="propack"`) decomposition path does NOT require the fftw *system library* to be installed at pin time; the package build itself compiles clean without it (base eigen/svd fallback). Pin **without** adding an fftw system dep — a new system-lib provisioning step for one sleeve is not worth it. |
| `GAS` | `gas_higher_moment` (T7) | **NO — ARCHIVED** | last archived `0.3.4.1` | **BLOCKED.** CRAN removed `GAS` on **2025-12-19** ("issues were not corrected despite reminders" — see `https://cran.r-project.org/package=GAS`). Confirmed two ways: (1) `available.packages()` against the pinned 2026-07-23 snapshot has no `GAS` row; (2) the canonical CRAN page 303-redirects to a removal notice pointing at `src/contrib/Archive/GAS/` (last tarball `GAS_0.3.4.1.tar.gz`, 2025-??). This is the design spec's **inverse** of what it anticipated — the spec flagged `rEDM` as the archival risk (depmixS4-class) and did not flag `GAS` at all. **T7 (`gas_higher_moment.R`) cannot ship as designed** until an operator decides between: (a) pin the last archived tarball via `remotes::install_version("GAS", version = "0.3.4.1")` (works — CRAN archive `install_version` resolves out of `Archive/` same as any other pinned version — but ships a package CRAN itself has flagged as having uncorrected issues, and it will need a `RcppArmadillo`-toolchain-heavy cold compile like MSGARCH/dtwclust below), or (b) retire T7 from this wave (same disposition as T12/`VineCopula`). **Not pinned in this commit** pending that call. |
| `MSGARCH` | `msgarch_regime` (T8) | **YES** | 2.51 | `NeedsCompilation: yes`, `LinkingTo: Rcpp, RcppArmadillo` — heavy compile, ~10-20 min cold (same class as `rmgarch`/`bsts` already pinned). Maintained (current release, no archive-history gaps). |
| `EMD` | `emd_multiscale` (T9) | **YES** | 1.5.9 | Deliberately `EMD`, **not** `Rlibeemd` — `Rlibeemd` links its own GSL binding and hits the exact stale-ABI trap (`undefined symbol: EXTPTR_PTR`) that the `gsl` pin above works around for `copula`; base `EMD` has **no** GSL dependency at all, so it sidesteps the whole class of failure. `NeedsCompilation: yes` but light (depends on `fields`, `locfit` — no C++ toolchain beyond what's already provisioned). |
| `fastICA` | `ica_residual_xsec` (T10) | **YES** | 1.2-7 | Safest of the nine — small dependency footprint (`Suggests: MASS` only), no exotic system libs. Installs fast even cold. |
| `dtwclust` | `dtw_pattern` (T11) | **YES** | 6.0.0 | Spec flagged "archival churn history — verify CRAN status pre-pin"; **verified clean** — continuous version history from `0.1.0` through `6.0.0` in `src/contrib/Archive/dtwclust/` with no removal gap, currently on CRAN at 6.0.0. `NeedsCompilation: yes`, `LinkingTo: Rcpp, RcppArmadillo, RcppParallel, RcppThread`, `SystemRequirements: GNU make` — heavy compile, ~10-20 min cold, same class as `MSGARCH`. |
| `rEDM` | `edm_nonlinear` (T13) | **YES** | 1.15.4 | Spec's flagged archival-risk package (depmixS4-class) — **verified STILL ON CRAN**, not archived. Confirmed two ways: `available.packages()` hit against the pinned snapshot, and the canonical CRAN page (`https://cran.r-project.org/package=rEDM`) resolves to the live package page at 1.15.4, not a removal notice. Continuous archive history (`0.4.4` → `1.15.4`, no gaps) — no evidence of a prior full removal-and-return cycle either. **T13 ships, is NOT skipped.** Swap-protocol (per plan T13 note, restated here for T13's implementer): if `rEDM` re-archives on a *future* snapshot bump, the `edm_nonlinear` sleeve must fail loud-and-skip (never silently degrade to a stub); the pre-identified replacement candidate is a base-R simplex-projection analog. Do **not** source `rEDM` from GitHub as a stopgap — pin discipline (the whole point of the dated snapshot) breaks the moment any package's provenance isn't the snapshot. |

**Bottom line: 6 of 7 packages verified available and pinned. `GAS` is the one
genuinely missing package — BLOCKED, not pinned, T7 needs an operator call.**
`rEDM`, the package the design spec called out by name as the archival risk, is
in fact fine; the actual risk was in an unflagged package. Re-run this check at
whatever later date the CRAN snapshot gets bumped again, for both reasons.

## How the check was run

Two independent methods, cross-checked to agree exactly:

```bash
# Method 1: available.packages() against the exact pinned snapshot
RENV_CONFIG_AUTOLOADER_ENABLED=FALSE Rscript -e '
options(repos=c(CRAN="https://packagemanager.posit.co/cran/2026-07-23"))
ap <- available.packages()
pkgs <- c("Rssa","GAS","MSGARCH","EMD","fastICA","dtwclust","rEDM")
present <- pkgs[pkgs %in% rownames(ap)]
missing <- pkgs[!pkgs %in% rownames(ap)]
cat("PRESENT:\n"); print(ap[present, "Version", drop=FALSE])
cat("MISSING:\n"); print(missing)
'

# Method 2: canonical CRAN package page (redirects to a removal notice if archived)
curl -sL "https://cran.r-project.org/package=<name>"
```

Both agreed: `GAS` missing (archived), the other six present at the versions in the
table above, and those six versions are IDENTICAL between the Posit snapshot and
CRAN's live page (no drift between the dated mirror and upstream for this closure).

## Pins

Appended to the `versions` vector in `scripts/install_r_worker_deps.sh` (6 of 7 —
see the file's own comment block for the full per-package rationale, including the
`GAS` exclusion note):

```r
Rssa      = "1.1",      # ssa_trend (T6)
MSGARCH   = "2.51",     # msgarch_regime (T8)
EMD       = "1.5.9",    # emd_multiscale (T9)
fastICA   = "1.2-7",    # ica_residual_xsec (T10)
dtwclust  = "6.0.0",    # dtw_pattern (T11)
rEDM      = "1.15.4"    # edm_nonlinear (T13)
```

## gmk provisioning

```bash
ssh gmk bash -s < scripts/install_r_worker_deps.sh
# or, on gmk directly:
bash /home/sibyl/sibyl/scripts/install_r_worker_deps.sh
```

Idempotent — already-pinned-and-matching packages are skipped (`requireNamespace` +
exact-version check). `MSGARCH` and `dtwclust` are cold source compiles, ~10-20 min
each; budget ~30-40 min total for this batch on a clean host.

**Verification claim:** a missing package fails LOUD, never silently. The script's
own final-state loop (`for (p in names(versions)) { present <- requireNamespace(p, ...) }`)
prints `MISSING` per package and `quit(status = 1)` if any are absent — a non-zero
exit fails the calling job (weekly retrain / CI / manual provisioning run) rather
than letting a sleeve silently fall back to a stub. At the sleeve level, each new
`r_strategies/<name>.R` should `library(<pkg>)` (not `requireNamespace` swallowed)
at its top so a missing package aborts that sleeve's weekly run with a visible
R error, not a quiet no-op — run each new sleeve once on gmk after provisioning to
confirm this (`Rscript r_strategies/<name>.R --as-of <date> ...`, per `CONTRACT.md`'s
CLI convention) before trusting it in the weekly roster.

## Open API disputes for T8 / T13 (recorded here so those tasks find them without re-litigating)

Per the plan, both are leg-contradicted panel disputes to resolve empirically once
the packages are actually installed and their exports can be inspected — **do not
guess; inspect the installed package**.

- **`MSGARCH::CreateSpec` form (T8, `msgarch_regime.R`):** two candidate call
  shapes were proposed by different panel legs and contradict each other:
  1. `CreateSpec(switch.spec = list(K = 2))`
  2. `CreateSpec(variance.spec = list(model = c("sGARCH", "sGARCH")))`

  Resolve at T8 implementation time against the INSTALLED 2.51 build: `args(MSGARCH::CreateSpec)`
  and/or `?MSGARCH::CreateSpec` to see which parameter name and shape the 2.51
  API actually accepts, then record the working call inline in the sleeve's
  header comment (not just here) so a future re-read of the sleeve doesn't have
  to rediscover it.

- **`rEDM` export names (T13, `edm_nonlinear.R`):** two candidate naming
  conventions were proposed and contradict each other:
  1. `EmbedDimension` / `Simplex` (PascalCase, older rEDM API style)
  2. `EmbedDim` / `simplex` (mixed/lowercase, newer style)

  Resolve at T13 implementation time by listing the installed 1.15.4 package's
  actual exports: `library(rEDM); ls("package:rEDM")` (grep for `mbed`/`implex`
  case-insensitively) — write the sleeve against whatever is ACTUALLY exported,
  and record the resolved names in the sleeve header. The plan also requires a
  code-level assertion that the `lib` window ends ≤ t−1 and strictly excludes
  the `pred` target rows (the classic rEDM look-ahead leak).

## Local install (this machine, user R lib)

Ran the SAME pinned-version install expression the script uses (`options(repos=...)`,
`remotes::install_version(p, version = want, ...)`), split by weight:

- **Light packages (`fastICA`, `EMD`, `Rssa`) — installed inline, synchronously.**
  Verified loadable:
  ```bash
  RENV_CONFIG_AUTOLOADER_ENABLED=FALSE Rscript -e 'library(fastICA); library(EMD); library(Rssa); cat("light ok\n")'
  ```
- **Heavy packages (`MSGARCH`, `dtwclust`, `rEDM`) — launched via `nohup` in the
  background** (RcppArmadillo/RcppParallel cold compiles, 10-20+ min each; do not
  block the session waiting on them):
  ```bash
  nohup env RENV_CONFIG_AUTOLOADER_ENABLED=FALSE Rscript -e '
  options(repos=c(CRAN="https://packagemanager.posit.co/cran/2026-07-23"))
  for (p in c("MSGARCH","dtwclust","rEDM")) {
    want <- c(MSGARCH="2.51", dtwclust="6.0.0", rEDM="1.15.4")[[p]]
    if (!requireNamespace("remotes", quietly=TRUE)) install.packages("remotes")
    remotes::install_version(p, version = want, dependencies = TRUE, upgrade = "never")
  }
  ' > /tmp/rstrat_p1_pkg_install.log 2>&1 &
  ```
  Log: `/tmp/rstrat_p1_pkg_install.log`. Check completion:
  ```bash
  tail -f /tmp/rstrat_p1_pkg_install.log        # follow live
  pgrep -fl "MSGARCH|dtwclust|rEDM"              # still running?
  RENV_CONFIG_AUTOLOADER_ENABLED=FALSE Rscript -e 'library(MSGARCH); library(dtwclust); library(rEDM); cat("heavy ok\n")'   # once done
  ```
- **`GAS` was NOT attempted locally** — it is archived off CRAN entirely (not a
  toolchain/compile failure), so there is no pinned version to install pending
  the T7 operator decision above.

If a local heavy install fails for toolchain reasons on this Mac (missing
gfortran/Rcpp headers etc. — Linux-tuned pins can behave differently on macOS),
mark that sleeve's smoke test skip-on-missing-package locally and rely on the gmk
provisioning run (Linux, already toolchain-provisioned per the script's header
comment) for the actual verification.

## See also

- `docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md` — Task 1 (this
  gate), Tasks 6-13 (the sleeves this gate unblocks)
- `docs/superpowers/specs/2026-07-23-rstrat-wave2-design.md` §4.1 — original
  package-risk table (predates this verification; superseded by the table above
  for `GAS`/`rEDM`)
- `scripts/install_r_worker_deps.sh` — the pinned `versions` vector itself


## T2 split-adjustment audit — LIVE VERDICT (2026-07-24)

Four-leg auditor vs the real 455-ticker gmk cache:
- 3-leg draft flagged 16 tickers — ALL crash false-positives (TGT −24.9%≈3/4 ×3.37 vol, SMCI −33%≈2/3 ×10.7, META, VTRS, ...). Leg (d) dollar-volume continuity eliminated 15/16.
- All five KNOWN real splits (NVDA/SMCI/AVGO 10:1, WMT 3:1, CMG 50:1) show ratio ≈1.0 → **the cache IS split-adjusted**.
- The one surviving signature — CRWD 2023-06-29 (144.98→35.98, ratio 0.248, $vol-continuous) — is a confirmed **data error**, not a split: CRWD never split, no such crash occurred, and the series continues at the new scale (pre-seam prefix ~4× mis-scaled; likely a source seam at ingest start). Every sleeve panel has been eating a fake −75% CRWD day. **OPS ticket 2368** filed for full-history re-ingest + audit re-run.

**GATE DECISION: T14–T17 volume sleeves UNBLOCKED** — the gate's question ("is the cache raw?") is answered NO with direct evidence; the single hit is a tracked per-ticker data bug, orthogonal to adjustment status.

## T8 `MSGARCH::CreateSpec` — RESOLVED (2026-07-24)

Both candidates were actually tried against the installed 2.51 build (`args(MSGARCH::CreateSpec)` inspected first, then both call shapes executed):

- Candidate 1, `CreateSpec(switch.spec = list(K = 2))` alone — **FAILS**:
  ```
  Error: you can only use the variable K if you specified one regime
         in variance.spec and distribution.spec
  ```
  `args(MSGARCH::CreateSpec)` shows the DEFAULT `variance.spec` is already
  `list(model = c("sGARCH", "sGARCH"))` (a 2-element vector, i.e. already
  2 regimes) — `switch.spec$K` is documented as an auto-EXPAND convenience
  for a caller who supplies a SINGLE-regime `variance.spec`/
  `distribution.spec`, not a free-standing "set K regimes" switch. Since
  candidate 1 leaves `variance.spec` at its own (already 2-regime) default
  while ALSO setting `K = 2`, the package's own guard rejects the
  redundant/ambiguous combination.
- Candidate 2, `CreateSpec(variance.spec = list(model = c("sGARCH",
  "sGARCH")))` — **WORKS**, returns `spec$K == 2`. This is in fact
  identical to `CreateSpec()`'s own bare default. **`msgarch_regime.R` uses
  this form** (with an explicit `distribution.spec = list(distribution =
  c("std", "std"))` added — a T8 design choice, not part of the disputed
  API question; see the sleeve's header for the rationale).
- (For completeness, a third combination — `CreateSpec(variance.spec =
  list(model = "sGARCH"), switch.spec = list(K = 2))`, i.e. single-regime
  `variance.spec` + the `K` auto-expand — ALSO works and produces an
  identical two-regime sGARCH spec. Not used in the sleeve since candidate
  2's explicit two-element vector is more direct and self-documenting.)

**Determinism (FitML):** verified empirically, not assumed. `FitML(spec,
win)` run twice on identical data (with default `ctr` and again with
`ctr = list(do.se = FALSE)`) produced `identical(fit1$par, fit2$par)` ==
`TRUE` and `identical(fit1$loglik, fit2$loglik)` == `TRUE` in all
combinations tried, max abs parameter diff `0`. `MSGARCH::FitML` optimizes
via `optim(method = "BFGS")` from automatically-chosen (non-random) starting
parameters (`?MSGARCH::FitML`'s Details, citing Ardia et al. 2019) — there
is no randomized-restart/stochastic-init step in the ML path (that class of
concern is `FitMCMC`-only, which this sleeve never calls per the plan). No
seed control exists or is needed. The sleeve's own end-to-end byte-identity
check (full `Rscript msgarch_regime.R` invocation, twice, on the same
synthetic fixture) also came back with `diff`-clean, byte-identical
`returns.jsonl`/`weights.jsonl` output.

**Regime-identification label-invariance check:** low-vol regime is
identified each refit from the CLOSED-FORM sGARCH(1,1) unconditional
variance `sigma_k^2 = alpha0_k / (1 - alpha1_k - beta_k)` computed directly
from that refit's fitted `alpha0_k`/`alpha1_k`/`beta_k` (NOT
`MSGARCH::UncVol()`, which simulates the full MIXED/regime-averaged process
and returns one number, not a per-regime disaggregation). Verified the
identification is invariant to which numeric label (1 or 2) the optimizer
happens to assign: fit a synthetic two-vol-regime series (chunked
alternating N(0, 0.005^2) / N(0, 0.03^2) blocks), then construct a
hand-swapped "regime 1 <-> regime 2" parameter vector (swapping
`alpha0`/`alpha1`/`beta`/`nu` AND the transition-probability
parametrization consistently via the fitted `TransMat`), and re-ran
`MSGARCH::State(spec, par = par_swapped, data = ret)` directly — the
RECOVERED low-vol-regime filtered probability (via the same sigma-ranking
method, now selecting the OTHER numeric index) was `1.05e-45`-close (float
noise) to the original, i.e. identical. See `msgarch_regime.R`'s header for
the summary and the T8 report for the full executed R trace.

## T13 `rEDM` export names — RESOLVED (2026-07-24)

Per the plan's instruction ("do not guess; inspect the installed package"),
listed the installed 1.15.4 build's actual exports:

```bash
RENV_CONFIG_AUTOLOADER_ENABLED=FALSE Rscript -e 'library(rEDM); print(sort(ls("package:rEDM")))'
```

```
 [1] "block_3sp"           "CCM"                 "circle"
 [4] "ComputeError"        "Embed"               "EmbedDimension"
 [7] "EvergladesFlow"      "Lorenz5D"            "MakeBlock"
[10] "Multiview"           "paramecium_didinium" "PredictInterval"
[13] "PredictNonlinear"    "sardine_anchovy_sst" "Simplex"
[16] "SMap"                "SurrogateData"       "TentMap"
[19] "TentMapNoise"        "Thrips"
```

**Resolved: candidate 1 — `EmbedDimension` / `Simplex` (PascalCase),
NOT `EmbedDim` / `simplex`.** `edm_nonlinear.R` (T13) calls both exactly as
exported. `args()` on both confirmed the parameter names the sleeve uses:

```
EmbedDimension(pathIn, dataFile, dataFrame, pathOut, predictFile, lib, pred,
  maxE, Tp, tau, exclusionRadius, columns, target, embedded, verbose,
  validLib, numThreads, showPlot, noTime)

Simplex(pathIn, dataFile, dataFrame, pathOut, predictFile, lib, pred, E, Tp,
  knn, tau, exclusionRadius, columns, target, embedded, verbose, validLib,
  generateSteps, parameterList, showPlot, noTime)
```

**`lib`/`pred` semantics — reverse-engineered empirically** (neither help
page fully specifies the output-row mapping): both take 1-based row-index
range strings `"start stop"` into `dataFrame` (not dates). Given
`Simplex(..., lib="A B", pred="C D", Tp=1)`, the output covers TARGET times
`C .. D+Tp` (one more row than the requested `pred` width — the leading row
at `C` is always `Predictions = NaN`, a padding artifact whose own anchor
`C - Tp` was never requested). The `Predictions` value at output row
`time = T` is the forecast of `x[T]` from the anchor at `T - Tp`, valid when
that anchor is in `[C, D]`. Forecasting genuinely beyond the last row present
in `dataFrame` is supported directly (`Observations` comes back `NaN` but
`Predictions` is still computed) — verified with `pred="198 200"` against a
200-row `dataFrame` and `Tp=1` (target 201 doesn't exist): `Predictions[time
=201]` was a real, non-NaN number.

**The classic rEDM leak — confirmed as a real, exploitable failure mode on
this installed version, not a theoretical concern:** expanding `lib` to
include rows chronologically AFTER a given anchor's own state (rows that
would be "future" relative to that anchor) measurably changes that anchor's
`Predictions`/`Pred_Variance` (checked directly: `lib="1 90"` vs `lib="1
105"` against the identical `pred="95 110"` request differ). `edm_nonlinear.R`
therefore always pins `lib` to `"1 <the earliest anchor position in the
current forecast batch>"` and asserts it in code every cycle
(`stopifnot(pos_boundary <= pos_min)`, `stopifnot(pos_boundary < pos_min +
1L)` — see the sleeve's header and the T13 report for the full derivation).

**Determinism:** `identical()` across two runs of `Simplex` with identical
arguments — `TRUE`. Same for `EmbedDimension`, including across
`numThreads=1` vs the default `4` — `TRUE`. Neither has an RNG step (pure
k-NN / least-squares math); `edm_nonlinear.R` never calls `rstrat_seed()`.
The sleeve's own end-to-end byte-identity check (full `Rscript
edm_nonlinear.R` invocation, twice, on the same synthetic fixture) also came
back `diff`-clean, byte-identical `returns.jsonl`/`weights.jsonl` output.

**Performance (microbench, run before committing to the batched-per-cycle
design):** one `EmbedDimension` call (`maxE=8`, 378-row lib / 126-row pred —
the production 504-bar-window E-search split) took ~0.04s; one `Simplex`
call (`lib` spanning 1500 rows, a 63-row batched `pred` — the production
forecast-batch size) took ~0.003s. A full ~1500-bar production history needs
~24 cycles of each (1500/63) — ~1s total, far under the 1800s budget. See the
T13 report for the full executed trace.
