# R-Strategy Wave-2 Phase 1 — Breadth — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Grow the rstrat roster from 23 scoring strategies to ~35 — 8 panel-backlog sleeves (T12 vine-copula DROPPED in panel review) + 4 volume/microstructure sleeves — all on contract v2 from day one, per spec `docs/superpowers/specs/2026-07-23-rstrat-wave2-design.md` §4, on the Phase-0 scaffold shipped in #1448.

**Architecture:** Every sleeve is a self-contained `r_strategies/<name>.R` obeying `CONTRACT.md` v2 (source `_common.R`, PIT via the shared loaders, emit returns + weights from ONE signal pass, `rstrat_seed(as_of, "<name>")` before any stochastic step). Python-side changes are minimal: one loader extension (vwap), one leaderboard-metadata sidecar, one audit script. No tournament/runner changes.

**Tech Stack:** R 4.x (7 new CRAN packages, pinned via the Posit dated snapshot), base-R range-vol helpers, Python 3.12 for audits/sidecar, pytest + Rscript smoke tests.

## Global Constraints

- Work in the `sibyl-rstrat-wave2-p1` worktree; git via literal `git -C /Users/dro/rice/sibyl-rstrat-wave2-p1`; never push/PR/merge from a subagent; never touch the primary checkout.
- Tests: `env -u VIRTUAL_ENV uv run pytest <paths> -q -o addopts=""` from the worktree (BOTH this and `.venv/bin/python -m pytest` must pass — the scripts-import lesson) after `uv sync --extra dev`.
- Every new sleeve: (1) sources `_common.R` with the 3-line `this_file`/`this_dir` preamble (copy from `null_equal_weight.R`); (2) obeys CONTRACT v2 — weights and returns from the same signal vector, `return[t+1] = Σ w[t]·r[t+1]` gross; (3) calls `rstrat_seed(opts$as_of, "<script-stem>")` immediately after `rstrat_parse_args()` if it has ANY stochastic step; (4) gets a `roster.toml` row with `weights = true` and the correct kind/theme/book/cost/timeout; (5) gets its package pinned in `scripts/install_r_worker_deps.sh`; (6) gets a CONTRACT.md table row; (7) passes the smoke + reconciliation tests below.
- Smoke/reconciliation harness: `tests/unit/research/test_weights_returns_consistency.py` — extend the parametrized smoke test with each new sleeve; xsec sleeves additionally join the full `Σw·r == return` reconciliation parametrization (1e-9 rel). Timing (long_only) sleeves reconcile via the SAME full parametrization — their books come from `rstrat_scaled_ew_book` (see the next constraint), so `Σw·r == return` holds per-name by construction; there is NO index-based or 1-asset shortcut (panel finding: the index's constituent set can differ from the book's).
- Cost/turnover conventions (pre-registered, spec §3.5): xsec/neutral books `cost_bps = 5.0`; long_only timing books `cost_bps = 2.0`. All new sleeves emit weights, so turnover is REAL (the assumed-turnover fallback should never fire for them).
- Sleeve output on the synthetic panel must be non-degenerate: ≥100 return rows, non-zero variance (the smoke test asserts both).
- PIT discipline — the ONE-LINE CONVENTION (panel-mandated), stated verbatim in every sleeve header and obeyed exactly: **"decision t: inputs ≤ t−1; earns r[t+1]."** Every rolling fit window is `(t−W, t−1]`; every z-score/momentum/vol window ends at t−1; the day-t (and later) realized returns appear ONLY in the return sum. The synthetic-panel reconciliation test is the weights-path tripwire; per-sleeve review checks the fit windows.
- **Scaled-EW book helper (panel-mandated, closes the index-decomposition break):** timing sleeves (T5–T9, T13) must NOT reconcile against `rstrat_market_index` — its per-date constituent set (coverage floor) can differ from the book's, breaking `Σw·r == return`. T4 adds `rstrat_scaled_ew_book(panel, w)` to `_common.R`: given the sleeve's OWN `rstrat_panel` and a scalar exposure series `w[t]`, it (a) defines the date-t constituent set PIT (names with a finite return at t in the panel), (b) emits `w_i[t] = w[t]/N_t` over exactly that set, and (c) computes the sleeve's realized `return[t+1] = Σ w_i[t]·r_i[t+1]` from the SAME panel (a name missing its t+1 bar realizes 0, reference-sleeve convention). The index (`rstrat_market_index`) is then only a SIGNAL input (momentum/vol estimation), never the return source. Reconciliation holds by construction and ALL sleeves join the full Σw·r parametrization — no 1-asset shortcut.
- DSR honesty: 12 new sleeves (T12 dropped) raise the ever-tried ledger 28 → 40 (41 if T13 ships) and the concurrent roster 25 → ~37; DSR deflates by max(concurrent, ever-tried). Intentional; do not "optimize" it.
- `r_strategies/retired/` is off-limits (retired sleeves stay retired; themes trend/regime/xsec each lost a member to the amnesty — the new sleeves in those themes are NEW hypotheses, not rebuilds of the retired ones; say so in each such sleeve's header).

---

### Task 1: Package-risk gate + pins

**Files:** Modify `scripts/install_r_worker_deps.sh`; Create `docs/runbooks/rstrat_wave2_p1_packages.md`

- [ ] **Step 1 (execution-time verification):** For each of `Rssa`, `GAS`, `MSGARCH`, `EMD`, `fastICA`, `dtwclust`, `rEDM` (`VineCopula` removed — T12 dropped): check current CRAN availability + latest version (`https://cran.r-project.org/package=<name>`, via the Posit snapshot mirror the script pins). Record verdicts in the runbook. rEDM is the known archival risk (depmixS4-class): if absent/archived, SKIP its sleeve (T13) and note the deferral — do NOT source from GitHub.
- [ ] **Step 2:** Append the 7 pins to the `versions` vector in `install_r_worker_deps.sh` (exact versions found in Step 1), with comments flagging: `EMD` deliberately over `Rlibeemd` (GSL ABI trap), `Rssa` WITHOUT the fftw system dep (pure-R fallback path), `rEDM` + swap-protocol pointer, heavy-compile note on `MSGARCH`/`GAS`/`dtwclust` (RcppArmadillo, ~10-20 min cold builds).
- [ ] **Step 3:** Runbook: per-package verdict table + the gmk provisioning command (`bash scripts/install_r_worker_deps.sh`) + verification (run each new sleeve once on gmk; a missing package fails LOUD in the weekly run, never silently).
- [ ] **Step 4:** Install the 7 packages LOCALLY (user lib, same script) so the smoke tests in later tasks actually run on this machine. If a local install fails for toolchain reasons, note it and mark that sleeve's smoke test skip-on-missing-package (runner-verified on gmk instead).
- [ ] **Step 5:** Commit `chore(rstrat): wave-2 P1 package pins + risk runbook (T1)`.

### Task 2: Price-cache split-adjustment audit (BLOCKING for T14-T17)

**Files:** Create `scripts/audit_price_cache_adjustment.py`; Test `tests/unit/scripts/test_audit_price_cache_adjustment.py`

**Spec §4.2:** volume sleeves multiply price×volume; if the cache holds RAW (unadjusted) bars, split dates fabricate −50%-style "returns" and volume discontinuities. The halt-gap guard does NOT catch splits (same-day rows exist).

- [ ] **Step 1 (panel-corrected, signature-based — a bare ratio band both fires on real crashes AND misses 3:2 splits):** the auditor flags a (ticker, date) as a SPLIT SIGNATURE only when ALL three hold: (a) close ratio within ±1.5% of a dyadic split ratio {1/5, 1/4, 1/3, 1/2, 2/3, 3/4, 3/2, 2, 3, 4, 5}; (b) same-day volume ratio moves in the INVERSE direction by ≥2× (a 2:1 split halves price and ~doubles volume); (c) the move does NOT retrace ≥50% within 3 bars (crash-bounce discriminator). Separately COUNT (not flag) extreme moves (ratio outside [0.5, 2.0]) as context. Pure function + CLI; report per-ticker signatures + the context counts.
- [ ] **Step 2:** Tests: clean panel (incl. a genuine −45% crash day + recovery) → 0 signatures; fabricated 2:1 split (price halves, volume doubles, no retrace) → exactly that date flagged; a 3:2 split → flagged (the old band missed it).
- [ ] **Step 3 (execution-time, gmk):** run against the real cache. Record the verdict in the runbook + `r_strategies/README.md`. **Gate:** ANY split signature (>0 tickers) → the cache is raw for those names → T14-T17 volume sleeves BLOCKED pending an operator adjustment decision; 0 signatures (Alpaca daily bars are split-adjusted by default) → proceed.
- [ ] **Step 4:** Commit `feat(rstrat): price-cache split-adjustment auditor (wave-2 P1 T2)`.

### Task 3: Survivorship stamp

**Files:** Modify `scripts/run_r_strategies.py` (leaderboard meta sidecar); Modify `r_strategies/README.md`; Test: extend `tests/unit/scripts/test_run_r_strategies.py`

- [ ] **Step 1:** After `save_leaderboard(board)` in `run()`, write `data/research/tournament_leaderboard_rstrat.meta.json` (same dir as the board, atomic tmp+rename): `{"universe": "survivor", "note": "455-ticker Alpaca-actives cache; membership is as-of-today (survivor-shaped) — PSRs are optimistic vs a delisted-inclusive universe (spec 2026-07-23 §4.3)", "as_of": <as_of>, "n_scored": <len(ok_names)>}`. Fail-soft (WARNING, never blocks).
- [ ] **Step 2:** Test: run() with fake scorer → sidecar exists, `universe == "survivor"`, `as_of` correct. Use the module-level `runner` idiom.
- [ ] **Step 3:** README: add the survivorship-bias statement to Operative Thresholds (the cache lacks delisted names; ingestion of delisted data is out of wave-2 scope; every leaderboard artifact carries the stamp).
- [ ] **Step 4:** Commit `feat(rstrat): survivor-universe stamp on leaderboard artifacts (wave-2 P1 T3)`.

### Task 4: Range-based vol helpers (base R, zero deps)

**Files:** Modify `r_strategies/_common.R`; smoke via T5's sleeve

- [ ] **Step 1:** Add next to `rstrat_gk_var`, same conventions (single-bar variance, vectorized over OHLC vectors):
  - `rstrat_parkinson_var(h, l)` = `(log(h/l))^2 / (4*log(2))`
  - `rstrat_rs_var(o, h, l, c)` = `log(h/c)*log(h/o) + log(l/c)*log(l/o)` (Rogers-Satchell)
  - `rstrat_yz_var(o, h, l, c, c_prev, k = 0.34)` = Yang-Zhang: `sigma_o^2 + k*sigma_c^2 + (1-k)*sigma_rs^2` composed from overnight `log(o/c_prev)`, open-to-close `log(c/o)`, and RS terms — implement the standard rolling composition as a helper that takes aligned vectors and a window `n`, returning the rolling YZ variance series (document the k convention).
  All three: `NA` on non-positive inputs (bar-sanity), never `stop()`.
- [ ] **Step 2:** Verify against hand-computed single-bar values in an Rscript -e snippet (record in commit body): a bar with h=l ⇒ parkinson 0; a doji o=c at mid-range ⇒ RS ≥ 0.
- [ ] **Step 3 (panel-mandated):** Add `rstrat_scaled_ew_book(panel, w)` per the Global Constraints entry: input = a `rstrat_panel` result + a named scalar exposure series `w` keyed by decision date t; output = `list(dates=, returns=, weights_list=)` where `weights_list[[t]]` is the equal-split book over the date-t finite-return constituent set scaled by `w[t]`, and `returns[t+1] = Σ w_i[t]·r_i[t+1]` computed from the SAME panel (missing t+1 bar realizes 0). This is the ONE shared book/return path for every timing sleeve (T5–T9, T13) — hand-rolling it per-sleeve is a review-rejectable offense (the wave-1 divergent-copies lesson).
- [ ] **Step 4:** Commit `feat(rstrat): range-vol helpers + shared scaled-EW book (wave-2 P1 T4)`.

---

## Sleeve tasks (T5–T17)

Common shape for EVERY sleeve task (the checklist below is implied by the Global Constraints; each task's spec gives only the signal math + package calls + roster row):
1. Write `r_strategies/<name>.R` (preamble → `rstrat_parse_args` → `rstrat_seed` if stochastic → PIT data load via shared loaders → walk-forward signal → book → same-pass returns+weights emission → CONTRACT-v1-compatible empty-write on thin data).
2. Roster row + CONTRACT.md table row + pin (already in T1).
3. Extend the smoke parametrization; xsec sleeves join the reconciliation parametrization.
4. Run: `env -u VIRTUAL_ENV uv run pytest tests/unit/research/test_weights_returns_consistency.py -q -o addopts="" -k <name>` → smoke (and reconciliation where applicable) PASS on this machine.
5. Commit `feat(rstrat): <name> sleeve (wave-2 P1 T<N>)`.

### Task 5: `range_vol_timing.R` — range-vol-managed momentum (base R, T4 helpers)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): market-vol = MEDIAN cross-name Yang-Zhang vol over the 21 bars ending t−1; momentum = sign of the index cumulative return over `(t−64, t−1]` (index used as SIGNAL only). Exposure `w[t] = clamp(0.10 / yz_vol_ann[t], 0, 1) × 1{mom > 0}`. Book + returns via `rstrat_scaled_ew_book` (T4) over the sleeve's own panel — never reconciled against `rstrat_market_index` (panel finding: constituent sets can differ).
- Roster: theme `vol`, book long_only, cost 2.0, timeout 900. Deterministic (no seed).

### Task 6: `ssa_trend.R` — SSA trend extraction (`Rssa`)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): rolling window `(t−252, t−1]` SSA on the index log-price (`ssa(x, L = 126, neig = 8)` default non-fftw decomposition) — 252×126 = L=N/2, the textbook separability sizing; an earlier amendment erroneously wrote 504 — corrected at T6 review; reconstruct groups 1:2 (`reconstruct(s, groups = list(1:2))`) = smooth trend; long when the reconstructed trend's 5-bar slope > 0, flat otherwise. Refit every 21 bars (pure-window refits; carry exposure between refits). Small-panel fallback (thin-data convention): when `avail < 252`, shrink to `window = max(126, avail − 1)`, `L = round(window / 2)` (window/2 now, matching L=N/2 — NOT window/4 — the same ratio held constant as the window shrinks); below that floor (`avail < 126`), skip the refit and carry the previous exposure forward. Weights: scaled EW book as in T5 (w ∈ {0,1}).
- Roster: theme `trend` (new hypothesis vs the retired wavelet — say so in header: trend EXTRACTION via eigentriple reconstruction, not multiscale band-pass), book long_only, cost 2.0, timeout 1800 (SSA on 252×126 is heavy-ish). Deterministic.

### Task 7: `tail_damped_vol_target.R` — time-varying tail damping (rugarch — AMENDED at T1: `GAS` is archived off CRAN 2025-12-19; per the plan's own archival rule we do not pin archived tarballs. The HYPOTHESIS (vol target damped by conditional tail thickness) is preserved via `rugarch`, already wave-1-pinned and maintained.)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): fit window `(t−504, t−1]` of index returns; `ugarchspec(variance.model = list(model = "sGARCH"), mean.model = list(armaOrder = c(0,0), include.mean = TRUE), distribution.model = "std")` → `ugarchfit` → `ugarchforecast(fit, n.ahead = 1)` for one-step σ̂; ν̂ = the fitted `shape` coef. Annualize σ̂ ×√252 (rugarch's sigma IS the conditional sd — no ν/(ν−2) correction needed, unlike GAS's scale). Exposure `w[t] = clamp(0.10/σ̂_ann, 0, 1) × clamp((ν̂ − 4)/6, 0, 1)` (ν̂ ≤ 4 ⇒ flat). Refit every 21 bars, carried stale between. Book + returns via `rstrat_scaled_ew_book`. ugarchfit solver is deterministic given data (`solver = "hybrid"`); on non-convergence emit the previous refit's params, and if the FIRST fit fails, flat (0 exposure) — never a partial/hand-rolled fallback.
- Header note: NEW hypothesis vs wave-1 `garch_vol_target` (which vol-targets only) — the delta IS the tail-damping factor; and vs the originally-planned GAS implementation (package archived, runbook entry documents it).
- Roster: theme `vol`, long_only, cost 2.0, 1800s. No new package pin (rugarch already provisioned).

### Task 8: `msgarch_regime.R` — Markov-switching GARCH regime (`MSGARCH`)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): 2-regime MS-GARCH on the index-return window `(t−756, t−1]`. **API dispute (Gemini vs Grok — resolve empirically at T1):** pin the exact `CreateSpec` form against the INSTALLED MSGARCH version (candidates: `switch.spec = list(K = 2)` vs two-element `variance.spec = list(model = c("sGARCH", "sGARCH"))`); record the working call in the runbook and write the sleeve against it. `FitML` (never FitMCMC); extract the LAST ROW of the filtered `State` probabilities of that fit (window ends t−1 ⇒ endpoint filtered ≡ smoothed, PIT-safe). Identify the low-vol regime EACH refit by the smaller unconditional σ computed from that refit's fitted params (labels are not stable across refits — panel finding; add a unit check on a synthetic two-vol series that the identification is invariant to label order). Exposure `w[t] = P_lowvol × 1{index momentum over (t−127, t−1] > 0}`, carried STALE between refits (refit every 42 bars) — no daily re-filtering (pinning the between-refit semantics the panel flagged as unspecified). Book + returns via `rstrat_scaled_ew_book`.
- Roster: theme `regime` (new hypothesis vs retired threshold_ar: LATENT-state vol switching, not observable-threshold routing — header note), long_only, cost 2.0, timeout 1800. `FitML` deterministic; if `FitMCMC` were used it would need the seed — use FitML.

### Task 9: `emd_multiscale.R` — empirical mode decomposition trend (`EMD`)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): rolling `emd(xt = <index log-price over (t−504, t−1]>, boundary = "wave")`; trend = residue + last IMF; long when log_price > trend at the window's last point; refit every 21 bars, carried stale. Boundary note (panel): `boundary="wave"` mirrors data WITHIN the window — it cannot access rows past t−1, so it is an endpoint-estimation artifact, not look-ahead; verify at implementation and say so in the header. Book + returns via `rstrat_scaled_ew_book`, w ∈ {0,1}.
- Roster: theme `trend`, long_only, cost 2.0, timeout 1800. EMD sifting is deterministic.

### Task 10: `ica_residual_xsec.R` — ICA-cleaned residual reversal (`fastICA`)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): rolling 126-bar window ending t−1 of the `rstrat_panel` return matrix. **Complete-case rule (panel: fastICA rejects NA):** restrict each window to names with a FULL 126-bar finite history in-window (others get weight 0 that rebalance); require ≥ 30 surviving names else flat. `fastICA(X, n.comp = 5, alg.typ = "parallel", fun = "logcosh", method = "C")` (pinned for reproducibility) after `rstrat_seed(opts$as_of, "ica_residual_xsec")`. Refit every 21 bars (panel: unspecified cadence = compute blowup); residuals for the BETWEEN-refit days use the frozen mixing matrix on each day's fresh window tail. Book = `rstrat_neutralize_weights(−zscore(residual at t−1))`, daily rebalance.
- Roster: theme `xsec` (new hypothesis vs retired pca_residual: ICA non-Gaussian factors vs PCA eigenportfolios — header note), book neutral, cost 5.0, timeout 1800. Joins the FULL reconciliation parametrization.

### Task 11: `dtw_pattern.R` — DTW nearest-neighbor continuation (`dtwclust`)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): per-name z-normalized trailing 20-bar return path ending t−1; DTW distance (`dtwclust::dtw_basic` via bulk `proxy::dist(..., method = "dtw_basic", window.size = 5)` — no R-level per-pair loops) to that SAME name's historical 20-bar windows, stride 5, lookback 504, **restricted to windows ending ≤ t−6** (panel CRITICAL: a window ending later has an unrealized next-5-bar forward return — look-ahead was baked into the draft spec); k = 25 nearest neighbors' realized next-5-bar forward returns → forecast = mean. Book = `rstrat_neutralize_weights(forecast)` recomputed every 5 bars; **carried weights are emitted EVERY day** (daily lines in weights.jsonl — the reconciliation is daily), realizing daily returns between rebalances. Universe `rstrat_cap_by_history(n_keep = 100, t0 = rstrat_selection_date(...))`.
- **Microbench gate (panel-mandated, BEFORE full implementation):** time one representative refit date (100 names × ~100 windows via proxy::dist) on this machine; projected full-history runtime > 1200s ⇒ shrink (n_keep = 50, stride 10) and re-bench; still over ⇒ DROP the sleeve and record the autopsy-style rationale. No ship-and-hope.
- Roster: theme `xsec`, neutral, cost 5.0, timeout 1800. Deterministic (pure distance math — no clustering step, deliberately: k-medoids init would add stochasticity for no edge). Reconciliation parametrization: YES (5-bar holds decompose per-day exactly — weights persist across the hold).

### Task 12: `vine_copula_xsec.R` — **DROPPED (panel review, 2026-07-24)**

Three legs independently identified that the advertised economics are not computable with `RVinePIT`: it is a SEQUENTIAL Rosenblatt transform following the vine order — only the LAST variable is conditioned on all others, so the per-name `u_i` are conditioned on different, order-dependent subsets and are not comparable cross-sectionally as "mispricing given the rest." A per-name symmetric conditional would need N separate vine fits per refit (compute-prohibitive: `RVineStructureSelect` on 20 names was already the plan's top budget risk), plus the draft additionally leaked in-sample (PIT computed on rows inside the fit window). The dependence family remains represented by wave-1's `copula_pairs`/`copula_tail_hrp`; a redesigned conditional-dependence sleeve may re-enter later as a NEW hypothesis via the normal backlog path. `VineCopula` is removed from the T1 pin list.

### Task 13: `edm_nonlinear.R` — empirical dynamic modeling forecast (`rEDM`) — CONDITIONAL on T1's CRAN verdict

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): embedding-dimension search (E 1..8) on the index-return window `(t−504, t−1]`, then simplex one-step forecast daily (re-search E every 63 bars). Exposure `w[t] = 1{forecast > 0}`; book + returns via `rstrat_scaled_ew_book`. **API names disputed by the panel (EmbedDimension/Simplex vs EmbedDim/simplex — legs contradict each other): resolve at T1 by listing the installed package's exports (`ls("package:rEDM")`), record in the runbook, write against what is actually exported.** `lib` must end ≤ t−1 and strictly exclude the `pred` target rows (the classic rEDM leak — assert it in code).
- Roster: theme `forecast`, long_only, cost 2.0, timeout 1800. Deterministic. Header: swap-protocol note (if rEDM re-archives, the sleeve fails loud-and-skipped; replacement candidate = base-R analog of simplex projection).

### Task 14: `amihud_illiquidity_xsec.R` — illiquidity-premium tilt (base R)

- Signal: per name, Amihud = rolling 63-bar mean of `|ret| / (close × volume)` (guard volume > 0; NA-drop); book = `rstrat_neutralize_weights(zscore(log(amihud)))` — long illiquid, short liquid, monthly rebalance (every 21 bars, held between).
- Roster: theme `xsec`, neutral, cost 5.0 — note in header: the REAL cost of trading illiquid names is higher than 5bps; the pre-registered flat model understates it, which the README survivorship/cost caveats already cover. Timeout 900. Deterministic. Reconciliation: YES.

### Task 15: `volume_price_confirm.R` — volume-confirmed continuation (base R)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): per name, return over `(t−22, t−1]` × 1{dollar-volume z > 0} = confirmed momentum; unconfirmed ×(−0.5) (fade). The z is the trailing 21-bar dollar-volume mean vs that SAME name's trailing 63-bar mean/sd, both windows ending t−1 (panel: reference unpinned). Book = `rstrat_neutralize_weights(signal)`, recomputed every 5 bars, carried weights emitted daily.
- Roster: theme `xsec`, neutral, cost 5.0, timeout 900. Deterministic. Reconciliation: YES.

### Task 16: `dollar_volume_reversal.R` — high-volume reversal (base R)

- Signal (decision t: inputs ≤ t−1; earns r[t+1]): Campbell-Grossman-Wang — signal = `−ret_5d × dollar_vol_z_5d`, BOTH computed on windows ending t−1 (5-bar return over (t−6, t−1]; volume z vs the trailing 63-bar reference ending t−1). Book = `rstrat_neutralize_weights(signal)`, daily rebalance.
- Roster: theme `meanrev`, neutral, cost 5.0, timeout 900. Deterministic. Reconciliation: YES.

### Task 17: `vwap_pressure.R` + `rstrat_load_ohlcv` vwap extension (base R)

- [ ] **Step 1 (loader):** extend `_common.R::rstrat_load_ohlcv` to also surface `vwap` (default `NA_real_` when the column is absent — mirrors the volume default; do NOT make it required). One-line CONTRACT.md data-layout note. Existing callers unaffected (they ignore extra columns).
- [ ] **Step 2 (sleeve):** per name, pressure = `(close − vwap)/vwap` (close above vwap = buying pressure); 5-bar mean pressure → continuation signal; book = `rstrat_neutralize_weights(pressure_z)`. LOUD coverage guard: a name with < 80% finite-and-positive vwap over the window is excluded; if < 20 names survive on a date, that date's book is empty (flat) — vwap coverage in the cache is unverified (Polygon rows may carry 0.0) and this sleeve must degrade honestly, not fabricate.
- Roster: theme `xsec`, neutral, cost 5.0, timeout 900. Deterministic. Reconciliation: YES.

---

### Task 18: Docs + integration gate + deploy

- [ ] **Step 1:** CONTRACT.md wave-2-P1 table (13 rows), README Status subsection + Components additions, SESSION_LOG entry (include the T2 audit verdict + any T13 deferral).
- [ ] **Step 2:** Full gate: `env -u VIRTUAL_ENV just pre-push` from the worktree — green required.
- [ ] **Step 3:** Verify discovery count: 37 files = 25 current + 12 new (T12 dropped; 36 if T13 deferred at T1).
- [ ] **Step 4:** Draft PR via `scripts/end-claude-session.sh rstrat-wave2-p1 --pr`; panel_review the behavioral diff (all legs) before merge; `just safe-merge` on green.
- [ ] **Step 5 (gmk deploy):** pull; `bash scripts/install_r_worker_deps.sh` (the 7 new packages — budget ~1-2h of compiles); seed trials for the new sleeves (same one-liner as P0 deploy — or just let Sunday's run seed them); verify the next Sunday 03:00 UTC run: ~37 scored (36 if T13 deferred), `n_trials_floor >= 40` (28 P0 + 12 new; 41 with T13), zero promotions still expected (new sleeves need 4-round streaks), runtime and MemoryMax headroom watched (12 more sleeves at workers=4; several in the 1800s tier — if wall-clock approaches 3h investigate before raising budgets). A timed-out sleeve still counts in the ever-tried ledger (seeded at discovery, before scoring) — no timeout-dodges-accounting hole.

**Deferred (explicitly NOT this plan):** contract-v2 retrofit of the remaining 22 wave-1 sleeves (incremental; promotion-eligibility is the forcing function); Phase 2 (cull-bar automation + HRP meta entrant on the accumulating vintages); Phases 3-5 per the spec; the "2 consecutive unscored weeks → ops ticket" tripwire.
