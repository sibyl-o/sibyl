# R Strategy Suite

R-authored continuous-PnL strategies that enter the autonomous **flywheel** as
tournament challengers. Each `*.R` is a self-contained, point-in-time
walk-forward backtest that emits a daily fractional-return series; the Python
harness scores that series into the `rstrat` `StrategyTournament` (PSR/DSR),
recomputes the leaderboard, and — best-effort — considers the winners for
auto-promotion to a `shadow_production` registry label.

**Paper / research only. Nothing here routes capital.** The `rstrat` tournament
is a *synthetic measurement domain*, not one of the seven trading domains. A
"promotion" flips a registry label that no live order path reads (the ADR-021
"$0 by construction" flywheel-honesty truth). This suite exists so R stops being
a fit-sidecar and becomes a first-class, self-scoring strategy *entrant* —
letting the flywheel rank R edges alongside everything else.

The wire contract these scripts obey lives in [`CONTRACT.md`](CONTRACT.md) — read
it before adding or editing a strategy.

## Components

### Infrastructure (shared scaffold, not scored)

| File | Purpose |
|------|---------|
| `_common.R` | Shared helpers (2026-07-21 consolidation): arg parsing (loud `--as-of`/`--out`), PIT price/return/OHLCV loading (`rstrat_load_prices`/`rstrat_load_returns`/`rstrat_load_ohlcv` — the SINGLE `date <= as_of` + halt-gap boundary), wide-panel builders (`rstrat_panel`/`rstrat_align`), market index (coverage-floored), PIT universe cap (`rstrat_cap_by_history`/`rstrat_selection_date`), book weights (`rstrat_neutralize_weights`), AR(1)/OU (`rstrat_fit_ar1`), MP edge (`rstrat_mp_edge`), GK + range-vol variance (`rstrat_gk_var`/`rstrat_parkinson_var`/`rstrat_rs_var`/`rstrat_yz_var`), scaled-EW book (`rstrat_scaled_ew_book`), worker count (`rstrat_cores`), JSONL writing. **Source this; keep each strategy to its signal logic — never hand-roll these.** |
| `CONTRACT.md` | The invocation/output/exit-code contract every strategy must satisfy, plus the per-wave shipping-history tables (same 3 columns as below, grouped by *when* a sleeve shipped rather than *what* it does) |
| `roster.toml` | Sidecar manifest — per-sleeve `kind`/`theme`/`timeout_s`/`cost_bps`/`assumed_daily_turnover`/`book`/`pit_confidence`/`weights`/`edge`/`pkg`, loaded fail-closed by `sibyl.research.rstrat_roster`. **`edge`/`pkg` are the source of truth for the roster tables below** — edit here, then `just rstrat-roster-fix`, never hand-edit the generated block |
| `../scripts/retire_r_strategy.py` | Retire CLI — move a dud script to `retired/`, deactivate its challenger, enqueue a theme-autopsy AUDIT ticket (90d dedup) |
| `../scripts/sync_rstrat_roster.py` | Regenerates the roster tables below from `roster.toml` (`--check`/`--apply`); wired into `/sync` + `just rstrat-roster-fix` |

### Sleeve roster

Grouped by **theme** (the axis you actually scan by — "what vol edges do I
have?"), not by wave (that's a shipping-history question; see
[`CONTRACT.md`](CONTRACT.md#strategies) for the per-wave tables instead). This
block is **generated** — edit `roster.toml`'s `edge`/`pkg` fields and run
`just rstrat-roster-fix`, don't hand-edit it.

<!-- BEGIN GENERATED ROSTER (scripts/sync_rstrat_roster.py) -->

**Roster census:** 35 scoring + 2 frozen-null = 37 discoverable · 3 retired.

### Trend

| File | Edge | Specialist package |
|------|------|--------------------|
| `bsts_trend_timing.R` | Bayesian structural time-series trend | bsts |
| `changepoint_trend_reset.R` | PELT change-point trend/vol regime reset | changepoint |
| `emd_multiscale.R` | EMD residue+IMF trend extraction | EMD |
| `kalman_trend.R` | State-space local-linear-trend following | KFAS |
| `ssa_trend.R` | SSA eigentriple-reconstruction trend-slope timing | Rssa |

### Regime / Change-Point

| File | Edge | Specialist package |
|------|------|--------------------|
| `hmm_regime_timing.R` | Gaussian-HMM regime risk-on/off index timing | HiddenMarkov |
| `hurst_regime_switch.R` | Rolling-Hurst momentum-vs-mean-reversion router | pracma |
| `msgarch_regime.R` | 2-regime MS-GARCH low-vol-probability momentum timing | MSGARCH |

### Volatility

| File | Edge | Specialist package |
|------|------|--------------------|
| `dcc_garch_corr_timing.R` | DCC-GARCH conditional-correlation risk-on/off | rmgarch |
| `evt_tail_managed.R` | EVT (GPD/POT) tail-managed trend | extRemes |
| `garch_vol_target.R` | eGARCH vol-targeted time-series momentum | rugarch |
| `har_qlike_vol_managed.R` | QLIKE-fit HAR realized-vol vol-managed timing | none (base R) |
| `range_vol_timing.R` | Yang-Zhang vol-managed momentum | none (base R) |
| `stochvol_timing.R` | Bayesian stochastic-volatility vol-managed momentum | stochvol |
| `tail_damped_vol_target.R` | GARCH-t vol target damped by tail thickness | rugarch |

### Forecast / Nonlinear

| File | Edge | Specialist package |
|------|------|--------------------|
| `edm_nonlinear.R` | Takens-embedding simplex-projection nonlinear forecast | rEDM |
| `frac_diff_longmemory.R` | ARFIMA fractional-differencing long-memory forecast | fracdiff |
| `var_leadlag.R` | VAR cross-asset lead-lag forecast | vars |

### Pairs / Cointegration

| File | Edge | Specialist package |
|------|------|--------------------|
| `cointegration_basket.R` | Johansen cointegrating-basket mean-reversion | urca |
| `copula_pairs.R` | Copula mispricing-index pairs (nonlinear/tail dependence) | copula |
| `tvecm_asym_pairs.R` | Threshold-VECM asymmetric cointegration pairs | tsDyn |

### Cross-Sectional Stat-Arb

| File | Edge | Specialist package |
|------|------|--------------------|
| `amihud_illiquidity_xsec.R` | Amihud illiquidity-premium cross-sectional tilt | none (base R) |
| `copula_tail_hrp.R` | HRP clustered on copula lower-tail-dependence distance | copula |
| `dtw_pattern.R` | Per-name DTW k-NN pattern continuation | dtwclust |
| `ica_residual_xsec.R` | fastICA-cleaned cross-sectional residual reversal | fastICA |
| `network_centrality_xsec.R` | Graphical-lasso correlation-network peripheral tilt | igraph, glasso |
| `quantile_reg_tail.R` | Cross-sectional conditional-quantile (tail) alpha | quantreg |
| `reference_xsec_reversal.R` | Short-horizon cross-sectional reversal (reference implementation) | none (base R) |
| `rmt_denoised_minvar.R` | Marchenko-Pastur/nonlinear-shrinkage min-variance | nlshrink, quadprog |
| `transfer_entropy_leadlag.R` | Nonlinear information-flow lead-lag network | RTransferEntropy |
| `volume_price_confirm.R` | Volume-confirmed momentum continuation | none (base R) |
| `vwap_pressure.R` | VWAP-pressure continuation | none (base R) |

### Mean-Reversion

| File | Edge | Specialist package |
|------|------|--------------------|
| `dollar_volume_reversal.R` | High-volume reversal (Campbell-Grossman-Wang) | none (base R) |
| `ibs_mean_reversion.R` | Internal Bar Strength intra-bar exhaustion mean-reversion | none (base R) |
| `ou_meanreversion.R` | Ornstein-Uhlenbeck half-life single-name mean-reversion | none (base R) |

### Frozen Nulls (non-promotable benchmarks)

| File | Edge | Specialist package |
|------|------|--------------------|
| `null_equal_weight.R` | Frozen null: always-long equal-weight universe index | none (base R) |
| `null_shuffled.R` | Frozen null: index returns block-shuffled, seed 20260723 | none (base R) |

### Retired

Culled via `scripts/retire_r_strategy.py` (evidence bar: 8 consecutive scored rounds with PSR < 0.30); moved to `r_strategies/retired/`, no longer discovered or scored.

| File | Edge | Specialist package |
|------|------|--------------------|
| `pca_residual_reversal.R` | Avellaneda-Lee RMT-cleaned eigenportfolio residual stat-arb | RMTstat |
| `threshold_ar_router.R` | SETAR/LSTAR threshold momentum/reversion router | tsDyn |
| `wavelet_multiscale_trend.R` | MODWT scale-separated multi-resolution trend | wavelets |

<!-- END GENERATED ROSTER -->

**Backlog closed out (wave-2 Phase 1).** `VineCopula` (vine copula, T12) was
**dropped in panel review**, not built — a sequential Rosenblatt transform
makes the "mispricing given the rest" cross-sectional comparison it was
meant to produce not actually computable per-name without N separate vine
fits per refit (compute-prohibitive); the dependence family stays
represented by `copula_pairs`/`copula_tail_hrp` (Pairs / Cointegration,
above). `tail_damped_vol_target` filled the backlog's "GAS higher-moment"
slot on `rugarch` after `GAS` was found archived off CRAN (see the Status
subsection below). Panel flagged `frac_diff_longmemory`/`hurst_regime_switch`
as thin-edge (daily-equity long-memory ≈ 0 / noisy Hurst estimate); kept for
BFS — the tournament pares. See the panel notes in `docs/SESSION_LOG.md`.

## Data Flow

```
r_strategies/<strategy>.R  ──Rscript──▶  data/research/r_strategy_returns/<name>.jsonl
        │  (--as-of / --data-dir / --out)          (daily {"date","return"} JSONL)
        │
        ▼
sibyl.research.r_strategy_runner.score_r_strategy   ← the LOUD-FAIL adapter
        │  • invokes the script (900s timeout, RENV_CONFIG_AUTOLOADER_ENABLED=FALSE)
        │  • non-zero exit / missing package / timeout / <2 returns → ok=False → round SKIPPED
        │  • never scores a failed/empty run as a zero round
        ▼
scripts/run_r_strategies.py::run                    ← the weekly orchestrator
        │  • discover_strategies() — every *.R except _-prefixed helpers
        │  • score_round_for_strategy_pnl → RoundResult (ic = PSR)
        │  • StrategyTournament(domain="rstrat").record_round()
        │  • compute_leaderboard()  +  best-effort _ensure_registry_entry / auto_promote
        ▼
data/research/tournament_state_rstrat.json          ← accumulating PSR/DSR leaderboard
        │
        ▼
(auto-promote gate) ──▶ registry `shadow_production` label  ← research-only; routes NO capital
```

Driven weekly by **`deploy/systemd-user/sibyl-r-strategies.{service,timer}`**
(Sunday 03:00 UTC, after the week's price-cache ingest).

## Status (2026-07-21)

- **Wave-1 expansion (2026-07-18): +20 price-only sleeves → 26 total.** Built
  BFS-style (research→code from `research/` digests + a full expert-panel consult);
  all 20 PIT-verified (adversarial per-file review) + smoke-tested (12 run clean on
  the local synthetic panel; the 8 package-heavy ones run on gmk against the real
  455-ticker cache). Packages provisioned on gmk + pinned in
  `scripts/install_r_worker_deps.sh`. `depmixS4` (archived off CRAN) → `HiddenMarkov`.
- **Original suite shipped & stable.** #1036 (harness + contract + reference) →
  #1037 (the four specialists + tournament runner) → #1045 (read parquet via
  `nanoparquet`, not `arrow`) → #1098 (auto-promote winners to shadow).
- **Review remediation + consolidation (2026-07-21, #1419/#1420/#1423/#1424).** An
  8-angle local review found a systemic selection-level PIT leak (universe caps
  ranked through `--as-of` = survivorship selection) — fixed via
  `rstrat_cap_by_history`/`rstrat_selection_date`. Two live-caught bugs: the
  tournament's `max_active` roster cap crashed on the 26-strategy run (now sized
  to the discovered suite); a "CI flake" was a real `TradeExecutor` bug (the
  exit-requote cooldown's `monotonic()` 0.0-sentinel suppressed the first
  requote after every reboot — fixed fleet-wide). Consolidation: nine shared
  `_common.R` helpers replaced ~30 divergent per-file copies, a halt-gap guard
  (>5 calendar-day gaps dropped, not booked as 1-day returns), and dcc/TE
  refit-window parallelization (`mclapply`, 33s→8s / 92s→15s on gmk).
- **Live on gmk, 26-strategy roster.** `sibyl-r-strategies.timer` `enabled` +
  `active`, `TimeoutStartSec=25200` (sized for 26 sequential strategies).
  **Post-consolidation round (2026-07-22) scored PSRs bit-identical to
  pre-consolidation for every deterministic strategy** — the regression proof:
  `kalman_trend 0.9554` · `ibs_mean_reversion 0.9932` ·
  `dcc_garch_corr_timing 0.9773` · `hmm_regime_timing 0.9510` ·
  `quantile_reg_tail 0.9431` ·
  `reference_xsec_reversal 0.9378` · `rmt_denoised_minvar 0.9368` ·
  `copula_tail_hrp 0.9072` · `frac_diff_longmemory 0.7893` ·
  `network_centrality_xsec 0.7116` · `evt_tail_managed 0.7108` ·
  `hurst_regime_switch 0.6448` · `cointegration_basket 0.5507` ·
  `transfer_entropy_leadlag 0.5463` · `var_leadlag 0.4922` ·
  `garch_vol_target 0.4853` · `tvecm_asym_pairs 0.4261` ·
  `har_qlike_vol_managed 0.4241` · `changepoint_trend_reset 0.3860` ·
  `threshold_ar_router 0.1832` · `wavelet_multiscale_trend 0.1176` ·
  `pca_residual_reversal 0.0933` (bsts/stochvol/ou moved within MCMC sampling
  noise / the intended AR(1)-convention unification).
- **`copula_pairs` has 0 rounds so far** — timed out (900s cap) on both
  post-deploy runs purely from CPU contention with the deploy's own
  51-daemon post-merge restart (170–186s on a quiet box); the next Sunday
  03:00 UTC idle run scores it. No code change needed.
- **No promotions yet.** The tournament is accumulating rounds with the DSR
  multiple-testing correction now honestly sized to the 26-strategy roster
  (`n_trials` raised accordingly) — no strategy has cleared the strict
  shadow-soak gate yet (and a promotion would only flip a research label
  regardless — see the honesty-layer framing at the top of this README).

### Wave-2 Phase 0 (2026-07-23)

Fixed the instrument before feeding it more sleeves — the shadow-promotion
gate had never actually been passable, so wave-1's leaderboard was
accumulating rounds no strategy could ever clear. Two design-phase
expert-panel consults (a 5-leg meta-layer consult + a 4-leg plan-critique
review) shaped the plan; every one of the 13 execution tasks got its own
adversarial code review before merge (`.superpowers/sdd/progress.md`; two
escalated to opus-adjudicated approval, two surfaced findings closed in an
immediate follow-up commit).

- **Three promotion blockers fixed.** (1) `pred_std` degeneracy floor — the
  inherited 0.05 threshold was tuned for prediction-*probability* std and
  rejected every real sleeve (daily-return-vol scale is ~0.005–0.02); the
  `StrategyTournament` subclass now floors at `MIN_RETURN_VOL_ANN = 0.01`
  (annualized). (2) `model_id_for` hook + `rstrat_` model-id prefix — the
  registry was being asked to promote the bare stem while sleeves registered
  under `rstrat_<name>`, a permanent `no_registered_artifact` hard-fail. (3)
  Empty parent lineage + `_reconcile_state` — R sleeves have no incumbent, so
  wave-1's `parent_model_id = rstrat_<name>` equalled the promotion target and
  tripped the self-promotion refusal; `_reconcile_state` also deactivates
  "ghost" challengers (a deleted `.R` left `active=True` forever, permanently
  inflating `n_active` for everyone's DSR correction).
- **`roster.toml` sidecar manifest.** Per-sleeve `kind`/`theme`/`timeout_s`/
  `cost_bps`/`assumed_daily_turnover`/`book`/`pit_confidence`/`weights`,
  loaded fail-closed by `sibyl.research.rstrat_roster` (unknown `kind`/`book`/
  `pit_confidence` values raise; a missing file or an unlisted sleeve falls
  back to the pre-registered defaults, so the manifest can never wedge the
  weekly run).
- **Net-of-cost scoring.** The round fed to the tournament is netted by the
  pre-registered cost model — turnover computed from actual contract-v2
  weights (`0.5·Σ|Δw|`, charged on the first return strictly after each
  weight date) where a sleeve emits them, else a flat assumed-daily-turnover
  drag. The on-disk JSONL always stays GROSS; only the scored round is net,
  and its `notes` carry a `net_of_cost(cost_bps=...)` marker.
- **Contract v2 — same-run weights emission.** An optional `--weights-out`
  captures the exact book the return series already consumed, in the same
  script pass (no reconstructed-from-returns path allowed). Promotion now
  *requires* `kind="strategy"` + `pit_confidence="high"` + a weights-emitting
  run this cycle (pre-filtered in `_maybe_auto_promote` before the round even
  reaches the DSR/streak gate). `reference_xsec_reversal` is the retrofitted
  exemplar; the `Σw·r == return` reconciliation invariant is test-pinned to
  1e-9.
- **Honesty note — one-time PSR shift.** `rstrat_write_returns` now
  serializes at `digits=10`; jsonlite's default (4 decimal places) was
  truncating sub-1% daily returns to ~2 significant figures. Every sleeve's
  historical JSONL gets slightly more precise at the next deploy, which
  shifts every PSR once, slightly, at that run — not a regression, a
  precision fix. (It also made the reconciliation invariant above possible;
  4dp truncation made 1e-9 exactness structurally unreachable.)
- **Ever-tried `n_trials` floor.** `strategy_trials` (PG-backed, append-only)
  seeds one row per discovered sleeve and floors the DSR multiple-testing
  correction at the domain's all-time ever-tried count — culling a dud frees
  a roster slot and compute, never shrinks the multiple-testing penalty
  everyone else pays.
- **Streak pauses, doesn't reset, on an unscored week.** A round a sleeve
  didn't produce this cycle (timeout, missing package, deploy-storm
  contention) pauses its consecutive-lead streak instead of zeroing it; a
  round it produced and lost still resets the streak normally.
- **Vintage snapshots.** Each weekly run appends an immutable
  `snapshots/asof=<date>/` copy (returns + weights) containing only sleeves
  that succeeded *this* run — a failed/timed-out sleeve's stale prior-week
  file is never copied in as if fresh (the mixed-vintage leak a panel review
  caught). This is the code-PIT substrate the future meta-layer entrant reads.
- **Frozen null sleeves.** `null_equal_weight` (always long the equal-weight
  universe index) and `null_shuffled` (the same index, 5-day-block-shuffled,
  fixed seed 20260723) anchor the tournament's false-positive floor —
  `kind="null"` in `roster.toml` makes both permanently promotion-ineligible
  and non-cullable (the retire CLI's own `kind` guard refuses outright on any
  row whose `kind != "strategy"`, before it moves a file, deactivates a
  challenger, or enqueues a ticket), but they still count toward `n_trials`
  (intentionally conservative). Both use the production `min_names=20`
  coverage floor so they see the same index every real sleeve sees, and both
  are costless by roster convention (a passive/frozen book has ~zero real
  turnover, so a costless null is the *harder*, more conservative bar).
- **Parallel runner.** `scripts/run_r_strategies.py --workers 4` (now the
  service default) runs a three-stage pipeline — sequential register, parallel
  score (`ThreadPoolExecutor`, each subprocess call carrying a per-worker
  `SIBYL_RSTRAT_CORES`/`OMP_NUM_THREADS`/`OPENBLAS_NUM_THREADS`/
  `MKL_NUM_THREADS` thread pin so W concurrent sleeves can't oversubscribe the
  box or reorder BLAS FP reductions), sequential record in discovery order
  (state mutation stays deterministic regardless of scoring-completion order).
  `roster.toml`'s `timeout_s` gives heavy sleeves their own tier (`copula_pairs`
  = 1800s vs the 900s default).
- **Retire CLI + evidence bar.** `scripts/retire_r_strategy.py <name> --reason
  ...` first resolves the sleeve's `roster.toml` row and refuses outright
  (prints `refusing to retire ...`, returns without touching the filesystem,
  the tournament, or the queue) on any `kind != "strategy"` row — nulls/metas
  are non-cullable by design, in code, not just by convention. For a real
  `kind="strategy"` sleeve it moves the script to `r_strategies/retired/`,
  deactivates its challenger, and enqueues a theme-autopsy `AUDIT` ticket
  (90-day dedup); it never touches the `strategy_trials` ledger (culling
  frees compute, not the DSR penalty already paid). Pre-registered evidence
  bar: 8 consecutive *scored* rounds with PSR < 0.30 — the CLI doesn't verify
  the bar itself, the operator does.

### Wave-2 Phase 1 (2026-07-24) — breadth

Grew the roster from 25 to 37 discoverable files (23 wave-1-survivor scoring
sleeves + 2 frozen nulls → 35 scoring + 2 nulls), closing most of wave-1's
panel-surfaced exotic-methods backlog. Per
`docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md`, on the
Phase-0 scaffold (contract v2 from day one — every new sleeve emits weights).

- **T1 — package-risk gate.** Verified all 7 candidate CRAN packages against
  the pinned Posit snapshot *before* any sleeve code was written against them.
  6 of 7 pinned clean (`Rssa`, `MSGARCH`, `EMD`, `fastICA`, `dtwclust`,
  `rEDM`) — `rEDM`, the package the design spec flagged BY NAME as the
  archival risk (depmixS4-class), turned out fine. **The actual surprise ran
  the other way: `GAS` (the planned higher-moment package for T7) was
  discovered archived off CRAN on 2025-12-19**, a package the spec hadn't
  flagged at all. T7 was amended in-flight: the hypothesis (vol target damped
  by conditional tail thickness) survives via `rugarch` (already wave-1-pinned,
  Student-t shape parameter standing in for GAS's higher-moment score) —
  `tail_damped_vol_target.R` ships as designed, just on a different package.
- **T2 — price-cache split-adjustment audit (live, blocking gate for the 4
  volume sleeves).** A 3-leg draft signature auditor flagged 16 tickers on the
  real 455-ticker gmk cache — all 16 turned out to be crash false-positives
  (TGT/SMCI/META/VTRS-style large-but-real down days that happened to land
  near a dyadic ratio); a 4th leg (dollar-volume continuity — a real split
  moves price and volume in *inverse* lockstep, a crash doesn't) eliminated
  15 of them outright. The one surviving signature, CRWD on 2023-06-29
  (144.98→35.98, ratio 0.248), is a confirmed **data error, not a split**:
  CRWD never split, no such crash occurred, and the series continues at the
  new scale afterward (a source-ingest seam, not price action) — tracked as
  **OPS ticket 2368** for a full-history re-ingest; every sleeve's panel
  carries one fake −75% CRWD day until that lands (bounded: 1 name of 455,
  dollar-neutral books). All five known real splits (NVDA/SMCI/AVGO 10:1,
  WMT 3:1, CMG 50:1) showed ratio ≈1.0, confirming **the cache IS
  split-adjusted** — gate passed, T14–T17 volume sleeves unblocked.
- **T3 — survivor-universe leaderboard sidecar.** Every leaderboard artifact
  now carries `tournament_leaderboard_rstrat.meta.json` stamped
  `universe="survivor"` + run date + scored-sleeve count, making the
  455-ticker Alpaca-actives survivorship bias an explicit, machine-readable
  provenance marker rather than an unstated caveat.
- **T4 — range-vol helpers + the shared scaled-EW book.** `rstrat_parkinson_var`/
  `rstrat_rs_var`/`rstrat_yz_var` join `rstrat_gk_var` in `_common.R`. The
  panel-mandated `rstrat_scaled_ew_book(panel, w)` is the bigger structural
  addition — see the Operative Thresholds entry below.
- **The 12 sleeves** (edge + package; full per-file table in the "Wave-2
  Phase 1 expansion" section of [`CONTRACT.md`](CONTRACT.md#strategies)):
  `range_vol_timing` (Yang-Zhang vol-managed momentum; base R),
  `ssa_trend` (SSA eigentriple trend-slope timing, 252/126 `L=N/2`; `Rssa`),
  `tail_damped_vol_target` (GARCH-t vol target × tail damping; `rugarch`),
  `msgarch_regime` (2-regime MS-GARCH low-vol-probability × momentum;
  `MSGARCH`), `emd_multiscale` (EMD residue+IMF trend extraction; `EMD`),
  `ica_residual_xsec` (fastICA-cleaned cross-sectional residual reversal,
  neutralized book — the wave's first; `fastICA`), `dtw_pattern` (per-name
  DTW k-NN pattern continuation, ≤t−6 neighbor exclusion; `dtwclust`),
  `edm_nonlinear` (Takens-embedding simplex-projection forecast; `rEDM`),
  `amihud_illiquidity_xsec` (illiquidity-premium tilt; base R),
  `volume_price_confirm` (volume-confirmed momentum continuation; base R),
  `dollar_volume_reversal` (Campbell-Grossman-Wang high-volume reversal; base
  R), `vwap_pressure` (VWAP-pressure continuation; base R + the
  `rstrat_load_ohlcv` vwap surface).
- **T12 (`vine_copula_xsec`) — DROPPED in panel review**, not built. Three
  legs independently found `RVinePIT`'s sequential Rosenblatt transform makes
  the advertised "mispricing given the rest" comparison not actually
  cross-sectionally comparable (only the last-conditioned variable in the
  vine order is symmetric); a per-name-symmetric version would need N
  separate vine fits per refit — compute-prohibitive. The dependence family
  stays covered by wave-1's `copula_pairs`/`copula_tail_hrp`.
- **Review process.** Every task got its own adversarial code review before
  merge (`.superpowers/sdd/progress.md`); two escalated to opus-adjudicated
  approval (T8 MSGARCH API dispute, T13 rEDM API dispute — both resolved by
  inspecting the *installed* package's exports rather than trusting either
  disputing panel leg). T11 (`dtw_pattern`) surfaced the wave's most serious
  finding: a fabricated-position bug where thin-neighbor-pool names were
  zero-fed instead of excluded, caught by an adversarial fixture and fixed
  pre-merge with a regression test. Full detail + the T2/T8/T13 empirical
  resolutions: `docs/runbooks/rstrat_wave2_p1_packages.md`.
- **Verification.** All 12 sleeves pass the shared reconciliation harness
  (`tests/unit/research/test_weights_returns_consistency.py`, 30 tests, both
  `uv run pytest` and `.venv/bin/python -m pytest` modes) — every sleeve
  reruns byte-identical on its synthetic fixture. Discovery count: 37
  non-underscore `.R` files (`tests/unit/scripts/test_run_r_strategies.py`,
  22 tests).

## Operative Thresholds & Gotchas

- **Survivorship bias — 455-ticker Alpaca-actives cache (wave-2 P1 T3).** The
  leaderboard's PSRs are optimistic vs a universe that includes delisted names.
  The price cache (`data/equities/prices/`) holds only currently-trading Alpaca
  actives, so a strategy that would have been stopped out by a delisted name never
  sees that loss. Every leaderboard artifact carries a metadata sidecar
  (`tournament_leaderboard_rstrat.meta.json`) stamped with `universe="survivor"`,
  the run date, and the count of scored sleeves — that sidecar is the canonical
  provenance marker. Ingestion of historical delisted data is out of wave-2 scope.
- **Price-cache adjustment verdict (wave-2 P1 T2, 2026-07-24).** The 455-ticker
  cache IS split-adjusted — verified by the 4-leg `scripts/audit_price_cache_adjustment.py`
  signature audit (0 split signatures after the dollar-volume-continuity leg; all five known
  real splits show ratio ≈1.0). One data-error exception: CRWD's pre-2023-06-29 prefix is
  ~4× mis-scaled (a source seam, not a split — OPS ticket 2368 tracks the re-ingest);
  until repaired, every sleeve's panel contains one fake −75% CRWD day (bounded: 1 name of
  455, dollar-neutral books). Volume sleeves cleared to ship. Full evidence chain:
  `docs/runbooks/rstrat_wave2_p1_packages.md`.
- **`rstrat_scaled_ew_book(panel, w)` is the ONE book/return path for every
  timing sleeve (wave-2 P1 T4, `_common.R`).** A timing sleeve (T5
  `range_vol_timing`, T6 `ssa_trend`, T7 `tail_damped_vol_target`, T8
  `msgarch_regime`, T9 `emd_multiscale`, T13 `edm_nonlinear`) computes a
  scalar exposure `w[t]` and must turn it into a book via this helper —
  **never** reconcile a timing sleeve's realized return against
  `rstrat_market_index` directly. The index's per-date coverage floor can
  drop names the sleeve's own panel still carries, so the two constituent
  sets can silently diverge and break `Σw·r == return` (a panel finding, not
  a hypothetical). `rstrat_scaled_ew_book` fixes the constituent set PIT from
  the sleeve's OWN panel, equal-splits `w[t]` over it, and computes
  `return[t+1]` from that SAME panel (a name missing its t+1 bar realizes 0)
  — reconciliation holds by construction and the index stays a SIGNAL input
  only (momentum/vol estimation), never the return source. Any future timing
  sleeve that hand-rolls its own index-reconciled book is a review-rejectable
  offense, same class as the wave-1 divergent-`_common.R`-copies lesson.
- **`rugarch`/`gosolnp` hybrid-solver seed must be pinned via
  `solver.control = list(rseed = <fixed>)` (T7 review finding).**
  `ugarchfit(..., solver = "hybrid")`'s last-resort fallback path
  (`gosolnp`) seeds its random restarts from wall-clock time when no seed is
  given — a fired fallback on any given historical vintage would make that
  day's refit non-reproducible, silently breaking the "same `--as-of` ⇒
  byte-identical output" invariant the whole suite relies on for
  deploy-verification diffing. `tail_damped_vol_target.R` pins
  `solver.control = list(rseed = 20260724L)`. **Latent open item, not fixed
  in this wave:** wave-1's `garch_vol_target.R` uses the identical
  `solver = "hybrid"` call with no `solver.control` rseed pin — same hole,
  pre-existing, out of wave-2 P1 scope. Any future hybrid-solver sleeve MUST
  pin this; fixing `garch_vol_target.R` is a follow-up.
- **`vwap_pressure`'s absent-day convention is a deliberate outlier — watch
  the first real-cache run.** Every other carried-book sleeve in this wave
  treats "book computed to empty this refit" as a valid flat day (0 weights,
  0 return, per the reference-sleeve convention). `vwap_pressure` instead
  emits **no weights row and no return row at all** when fewer than
  `MIN_SURVIVORS = 20` names clear its LOUD ≥80%-of-63-bar
  finite-and-positive vwap coverage floor on a refit — an explicitly
  *different*, more conservative convention, adopted because real vwap
  coverage in the cache is unverified (Polygon rows may carry `0.0`) and this
  sleeve must degrade honestly rather than fabricate a flat day it can't
  actually vouch for. Confirm on gmk's first real-cache run whether this
  ever actually fires (the synthetic fixture can't tell us); if it fires
  often, that's a cache-coverage finding in its own right, not a bug in the
  sleeve.
- **DTW's `≤ t−6` neighbor-window exclusion is the pattern for any future
  forward-return-neighbor method (T11 review).** `dtw_pattern.R`'s k-NN
  historical-window search must exclude any candidate window ending later
  than `t − MIN_GAP_BARS` (5), i.e. `e_max <- i - MIN_GAP_BARS`: a window
  ending later than that has an unrealized next-5-bar forward return at
  decision time, which is look-ahead baked into the training pool, not just
  the query point. The wave's first draft got this wrong (a plan-level
  amendment caught it before code, and the T11 review then caught a second
  bug — thin-neighbor-pool names silently zero-fed instead of excluded,
  fabricating a position). Any sleeve whose signal is "find historical
  analogs and use their subsequent realized outcome" needs the equivalent
  gap — the exclusion isn't specific to DTW, it's structural to
  forward-return-labeled nearest-neighbor methods.
- **`MIN_RETURN_VOL_ANN = 0.01`** (`strategy_tournament.py::StrategyTournament`)
  — the promotion-eligibility degeneracy floor, in ANNUALIZED daily-return-vol
  units (`AUTO_PROMOTE_MIN_PRED_STD = MIN_RETURN_VOL_ANN / sqrt(252)` is what
  actually gates `pred_std`). Don't confuse this with the base `Tournament`
  class's 0.05 floor, which is prediction-*probability* std for the binary
  domains — a different scale entirely.
- **Cost model constants** (`roster.toml`, consumed by
  `r_strategy_runner.apply_cost_model`): long-only timing themes (trend/
  regime/vol/forecast-long_only) run `cost_bps = 2.0`,
  `assumed_daily_turnover = 0.05`; neutral cross-sectional/pairs/mean-reversion
  themes run `cost_bps = 5.0`, `assumed_daily_turnover = 0.25`; the two frozen
  nulls are `cost_bps = 0.0` (a costless null is the conservative/harder false-
  positive floor, not a free pass). `net_t = gross_t − turnover_t × cost_bps /
  1e4`.
- **Snapshot path:** `data/research/r_strategy_returns/snapshots/asof=<run-date>/`
  — append-only, one immutable directory per weekly run, only this-run-
  successful sleeves (returns + `weights/` where emitted).
- **Workers / timeout tiers.** `run_r_strategies.py --workers 4` is the service
  default (`sibyl-r-strategies.service`); `--workers 1` reproduces the exact
  old sequential behavior for deploy verification. Per-sleeve timeout defaults
  to 900s (`r_strategy_runner.DEFAULT_TIMEOUT_S`); `roster.toml`'s `timeout_s`
  overrides per sleeve (`copula_pairs = 1800`). Unit `TimeoutStartSec=21600`
  (6h) sizes the whole run for ~40 sleeves / 4 workers at the heavy tier fully
  hung, not for 40 sequential.
- **`rstrat_write_returns` serializes at `digits=10`**, not jsonlite's default
  4 decimal places — the old default truncated sub-1% daily returns to ~2
  significant figures, silently degrading the on-disk return series and
  making the contract-v2 `Σw·r == return` reconciliation invariant
  structurally unreachable at any tolerance tighter than the truncation
  error. This shifted every historical sleeve's PSR once, slightly, at the
  deploy that shipped it — a precision fix, not a regression; don't mistake a
  post-deploy leaderboard delta of that shape for a real behavior change.
- **`roster.toml`** is the sidecar manifest (see `sibyl.research.rstrat_roster`)
  — fail-closed on an unknown `kind`/`book`/`pit_confidence` value or an
  unknown field (typo protection), fail-open (pre-registered defaults) on a
  missing file or an unlisted sleeve. `kind="strategy"` is the only
  promotion-eligible value; `kind="null"`/`"meta"` measure but never promote.
- **Frozen nulls never promote, never get culled.** `null_equal_weight` /
  `null_shuffled` are permanently `kind="null"` in `roster.toml`; they DO
  count toward `n_trials` (intentional — a harder promotion bar for everyone
  else), but the retire CLI's own `kind` guard (a real code check —
  `retire()` resolves the roster row first and returns immediately, before
  touching the file/tournament/queue, on any `kind != "strategy"` row) and
  the promotion pre-filter both key off `kind`, so neither path ever touches
  them.
- **Retire CLI evidence bar (pre-registered): 8 consecutive scored rounds with
  PSR < 0.30.** That threshold check is a separate concern from the `kind`
  guard above — `scripts/retire_r_strategy.py` doesn't verify the bar itself,
  it's an operator judgment call the CLI executes on once a `kind="strategy"`
  row clears the guard. It never writes to `strategy_trials` (the ever-tried
  count is permanent regardless of culling).
- **Loud failure is the contract.** A missing package or a data error MUST exit
  non-zero — never write a degenerate series and exit 0 (that masquerades as a
  no-edge strategy the PSR scorer can't distinguish). `run_r_strategy` special-cases
  `"there is no package called"` into an explicit "missing R package" error.
- **`MIN_SCOREABLE_RETURNS = 2`** (`r_strategy_runner.py`) — a run with fewer
  returns is treated as *no signal* (round skipped), distinct from *failure*. An
  empty output file is a valid no-signal result, not an error.
- **PIT discipline.** Every weight on day *t* uses only data through *t-1* (or *t*
  for that day's realized return). `_common.R::rstrat_load_prices` enforces
  `date <= as_of`; don't defeat it.
- **Halt-gap guard (2026-07-21).** The shared return loaders drop any "daily"
  return spanning > `GAP_MAX_CAL_DAYS = 5` calendar days between available rows —
  a halt/gap reopen move booked as a 1-day return is the classic short-horizon
  reversal-Sharpe inflator (review finding). All scoring strategies inherit this
  via `rstrat_load_returns`/`rstrat_panel`/`rstrat_market_index`.
- **Scaffold is consolidated — don't fork it back.** The wide [date × ticker]
  matrix, OHLCV loading, dollar-neutral weights, AR(1)/MP-edge/GK math each had
  2–13 divergent per-file copies before 2026-07-21 (each copy could drift
  PIT-wrong independently). They now live once in `_common.R`; a new strategy
  that hand-rolls any of them should be rejected in review. `dcc` and
  `transfer_entropy` additionally fan their refit windows across
  `rstrat_cores()` via `mclapply` (each refit is a pure function of its own
  strictly-prior window; carry-forward state is replayed sequentially).
- **Compute / parallelism.** Per-strategy Rscript timeout is **900s**
  (`DEFAULT_TIMEOUT_S`). R already links multi-threaded OpenBLAS on gmk, so
  matrix ops (eigen/cov/regression) fan across cores for free. For the
  *embarrassingly-parallel* inner loops — `copula_pairs`' per-pair copula fits
  (the sole strategy that overran the old 600s cap) — use
  `_common.R::rstrat_cores()` (all logical cores by default; `SIBYL_RSTRAT_CORES`
  caps it so the runner can avoid oversubscription if it ever runs strategies
  concurrently). `copula_pairs` fits its top-75 correlation-ranked candidate
  pairs in parallel via `mclapply`, THEN applies pair-disjointness to the
  survivors (not before fitting — a panel-review fix, see the wave-1 commit
  history: applying disjointness pre-fit let a failed high-corr pair wrongly
  block a lower-corr pair sharing its tickers). ~185s on gmk's real 455-ticker
  cache, well under the 900s cap. GPU (the 780M iGPU / ROCm) is **not** used —
  matrices are too small and the cost is iterative model-fitting, not big
  matmuls; the GPU is for the DL side, not R.
- **Specialist packages must be provisioned on the host** via
  [`scripts/install_r_worker_deps.sh`](../scripts/install_r_worker_deps.sh) — the
  script's `versions` vector is the SoT (32 pinned packages as of wave-2 P1:
  the original `urca`/`extRemes`/`KFAS`/`vars`/`rugarch`/`nanoparquet` set,
  the 16 wave-1 additions incl. `wavelets`, plus 6 wave-2 P1 additions —
  `Rssa`/`MSGARCH`/`EMD`/`fastICA`/`dtwclust`/`rEDM`; `GAS` was verified
  ARCHIVED off CRAN 2025-12-19 and deliberately never pinned, see the wave-2
  P1 Status subsection above). A host missing one skips that strategy's
  round loudly; it never silently degrades.
  Verify with [`scripts/verify_r_worker_libs.py`](../scripts/verify_r_worker_libs.py).
- **`nanoparquet`, not `arrow`.** `arrow`'s libarrow C++ source build is a fragile
  20–30 min provision on a fresh host; `nanoparquet` (pure C) reads the
  pyarrow-written price parquets in seconds. Do not reintroduce `arrow`.
- **Price cache is the input SoT** — `data/equities/prices/<TICKER>.parquet`
  (the `EquityDataStore` layout: `date, open, high, low, close, volume, vwap`).
  Absent on the mac dev box (0 files); populated on gmk. To dry-run locally you
  must ingest the equities price cache first.
- **`--skip-promote`** on `run_r_strategies.py` scores rounds + recomputes the
  leaderboard but skips the auto-promotion step (useful for a read-only backtest).
- **Adding a strategy:** drop `<name>.R` in this dir, `source("_common.R")`, obey
  `CONTRACT.md`, add its package to `install_r_worker_deps.sh` + the CONTRACT table.
  `discover_strategies()` picks it up automatically on the next weekly run — no
  Python change needed. Prefix helper files with `_` to exclude them.

## See Also

- [`CONTRACT.md`](CONTRACT.md) — the strategy wire contract (invocation, output, rules)
- `src/sibyl/research/r_strategy_runner.py` — the loud-fail subprocess adapter
- `scripts/run_r_strategies.py` — the weekly orchestrator (discover → score → promote)
- `src/sibyl/research/strategy_tournament.py` — PSR/DSR `StrategyTournament`
- `deploy/systemd-user/sibyl-r-strategies.{service,timer}` — the weekly driver
- `scripts/install_r_worker_deps.sh` · `scripts/verify_r_worker_libs.py` — R package provisioning
- `docs/adr/021-measurement-first-flywheel.md` — why "shadow promotion" routes no capital
