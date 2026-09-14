# R Strategy Suite

R-authored research strategies with two deliberately separate paths. The
`strict/` references emit target decisions into the validated Python replay.
The root-level legacy sleeves remain self-contained return-series generators
that can be scored into the historical `rstrat` leaderboard.

**Research only. Nothing here routes capital, and all automatic R promotion is
refused.** Strict reports hard-code `promotion_eligible: false`; the legacy
wrapper and the generic `rstrat` domain boundary both refuse auto-promotion and
preserve existing registry state. Explicit operator promotion commands for
non-R workflows are unchanged.

The wire contract these scripts obey lives in [`CONTRACT.md`](CONTRACT.md) — read
it before adding or editing a strategy.

**Current review status (2026-09-14):** the
[correctness review and draft fixes](../docs/audits/2026-09-14-r-strategy-correctness-review.md)
cover all 41 R files. This revision addresses EDM embedding-selection leakage,
stale/invalid output acceptance, copula gross exposure, EVT's zero-shape formula,
SSA's arbitrary price-origin dependence, and the ICA/PCA description.
**Promotion evidence remains blocked** by the unresolved data, execution,
failure-handling and statistical issues in that report and the
[July full-suite audit](../docs/audits/2026-07-29-r-strategy-suite-followup.md).
Historical PSR/DSR values are not evidence of a validated trading edge.

## Strict references

`strict/reference_strategies.R` contains the package-light equal-weight and
cross-sectional-reversal target generators. It is intentionally below a
subdirectory, outside the root-only legacy discovery path. The offline command
`scripts/run_r_backtest.py` validates content-hashed sessions, as-known
membership, raw prices and corporate actions; runs R under `--vanilla`; then
replays both the strategy and its date-seeded weight-permutation control through
the same Decimal share/cash engine. See
[`src/sibyl/research/r_backtest/README.md`](../src/sibyl/research/r_backtest/README.md)
for the exact manifest, protocol, accounting, and evidence contract.

The strict path preserves Python's canonical security-ID order in R, writes
numeric targets at 17-digit precision, and records the pinned R RNG behavior.
Its ledger is historical/descriptive evidence only; passing accounting checks
does not establish data authenticity, investment merit, or promotion eligibility.

## Components

### Infrastructure (shared scaffold, not scored)

| File | Purpose |
|------|---------|
| `_common.R` | Shared helpers (2026-07-21 consolidation): arg parsing, `date <= as_of` price/return/OHLCV loading, wide-panel builders, market index, history-capped selection within the current survivor universe, book weights, AR(1)/OU, MP edge, range-vol variance, scaled-EW book, worker count, JSONL writing. **Source this; keep each strategy to its signal logic — never hand-roll these.** The follow-up audit documents remaining calendar, same-day-membership, validation, and failure-semantics defects in the shared paths. |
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
| `ica_residual_xsec.R` | Fixed-rank PCA-equivalent residual reversal via fastICA | fastICA |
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
        │  • non-zero exit / missing package / timeout / <2 rows → round SKIPPED
        │  • validates fresh staging outputs before publishing canonical files
        │  • remaining gap: upstream failures already converted to finite zeros
        ▼
scripts/run_r_strategies.py::run                    ← the weekly orchestrator
        │  • discover_strategies() — every *.R except _-prefixed helpers
        │  • score_round_for_strategy_pnl → RoundResult (ic = PSR)
        │  • StrategyTournament(domain="rstrat").record_round()
        │  • compute_leaderboard() + exploratory/non-promotable metadata
        ▼
data/research/tournament_state_rstrat.json          ← accumulating PSR/DSR leaderboard
        ╳
automatic promotion refused; existing registry state is not opened or changed
```

Driven weekly by **`deploy/systemd-user/sibyl-r-strategies.{service,timer}`**
(Sunday 03:00 UTC, after the week's price-cache ingest).

## Historical status (2026-07-29)

- **Audit status at the time: blocked.** A second full-suite review found one critical
  Wave-2 look-ahead plus unresolved suite-wide PIT, session-calendar,
  failure-masking, stale-output, book-validation, and tournament-statistics
  defects. See the [follow-up audit](../docs/audits/2026-07-29-r-strategy-suite-followup.md)
  for file/line evidence and the remediation order.
- **Census at the time:** 35 scoring sleeves + 2 frozen nulls = 37 discoverable;
  3 additional sleeves are retired and excluded by root-only discovery.
- **Historical shipping record:** the original six and Wave-1's 20 additions did
  ship, and later commits consolidated helpers, added roster/cost/weight plumbing,
  retired three low performers, and added 12 Wave-2 sleeves. Those facts are not
  a current correctness approval. In particular, the current-file universe is
  still survivor-shaped and the five-calendar-day gap heuristic is not a
  canonical exchange-session calendar.
- **Historical gmk PSR snapshots are non-authoritative.** The 2026-07-22
  26-sleeve run remains useful as deploy/regression history, but the follow-up
  audit shows that those returns and later nested weekly PSRs cannot be used as
  clean evidence of edge without regeneration.
- **Promotion should remain held.** A registry promotion still routes no capital,
  but current contract-v2 validation and statistical evidence are insufficient
  even for a trustworthy research-label decision.

### Wave-2 Phase 0 (2026-07-23)

Added promotion and measurement instrumentation before feeding it more sleeves.
The follow-up audit found that several safeguards remain incomplete, so this
section is a shipping-history record rather than current validation. Two
design-phase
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
  1e-9 on covered synthetic fixtures. At that release, runtime promotion checked
  only that a successful run left at least one parseable weights row. The
  September revision adds fresh-artifact, date, finiteness and ticker-key
  validation; book constraints, leverage and reconciliation remain blockers.
- **Historical precision change.** At that release, `rstrat_write_returns`
  switched to `digits=10`; jsonlite's default (4 decimal places) was
  truncating sub-1% daily returns to ~2 significant figures. Every sleeve's
  regenerated JSONL could therefore change its PSR because of serialization
  precision alone. The September revision uses `digits=NA` in both writers;
  the old four-decimal output could not support 1e-9 reconciliation.
- **Trial-count plumbing is incomplete on the rstrat path.** The append-only
  `strategy_trials` ledger and a global DSR helper exist, but the weekly runner
  calls `score_r_strategy` without `n_trials`, so each daily-return PSR currently
  uses the default `n_trials=1`. The leaderboard then applies a second DSR to
  overlapping full-history weekly PSRs. This is RSTRAT-031, not a settled gate.
- **Streak pauses, doesn't reset, on an unscored week.** A round a sleeve
  didn't produce this cycle (timeout, missing package, deploy-storm
  contention) pauses its consecutive-lead streak instead of zeroing it; a
  round it produced and lost still resets the streak normally.
- **Vintage snapshots.** Each weekly run appends an immutable
  `snapshots/asof=<date>/` copy (returns + weights) containing only sleeves
  that succeeded *this* run — a failed/timed-out sleeve's stale prior-week
  file is never copied in as if fresh (the mixed-vintage leak a panel review
  caught). The remaining exit-0/no-write stale-artifact hole (RSTRAT-029) is
  closed by fresh staging and validation in the September revision.
- **Frozen null sleeves.** `null_equal_weight` (always long the equal-weight
  universe index) and `null_shuffled` (the same index, 5-day-block-shuffled,
  fixed seed 20260723) were intended to anchor the tournament's false-positive floor —
  `kind="null"` in `roster.toml` makes both permanently promotion-ineligible
  and non-cullable (the retire CLI's own `kind` guard refuses outright on any
  row whose `kind != "strategy"`, before it moves a file, deactivates a
  challenger, or enqueues a ticket), and they remain in the active leaderboard
  count. Both use the production `min_names=20` coverage floor. The follow-up
  audit found that the shuffled null has exactly the same PSR as its source under
  the permutation-invariant scorer, while the equal-weight null is daily
  rebalanced but declared zero-turnover/zero-cost; neither currently supplies
  the claimed timing false-positive floor.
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
  (90-day dedup); it never touches the `strategy_trials` ledger. The current
  rstrat scoring path does not consume that ledger correctly, and retirement
  changes the active-roster leaderboard correction; see RSTRAT-031. Pre-registered evidence
  bar: 8 consecutive *scored* rounds with PSR < 0.30 — the CLI doesn't verify
  the bar itself, the operator does.

### Wave-2 Phase 1 (2026-07-24) — breadth

Grew the roster from 25 to 37 discoverable files (23 wave-1-survivor scoring
sleeves + 2 frozen nulls → 35 scoring + 2 nulls), closing most of wave-1's
panel-surfaced exotic-methods backlog. Per
`docs/superpowers/plans/2026-07-24-rstrat-wave2-phase1-breadth.md`, on the
Phase-0 scaffold (contract v2 from day one — every new sleeve emits weights).
The descriptions below record the intended design. The follow-up audit found
implementation disagreements in EDM, DTW, the shared scaled-EW membership path,
and all five investable OHLCV/cross-sectional sleeves; consult the audit before
treating any `t-1` or PIT statement here as verified.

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
  `ica_residual_xsec` (fixed-rank PCA-equivalent residual reversal via fastICA,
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
- **Historical review process.** Every task got its own adversarial code review before
  merge (`.superpowers/sdd/progress.md`); two escalated to opus-adjudicated
  approval (T8 MSGARCH API dispute, T13 rEDM API dispute — both resolved by
  inspecting the *installed* package's exports rather than trusting either
  disputing panel leg). T11 (`dtw_pattern`) surfaced the wave's most serious
  finding: a fabricated-position bug where thin-neighbor-pool names were
  zero-fed instead of excluded, caught by an adversarial fixture and fixed
  pre-merge with a regression test. Full detail + the T2/T8/T13 empirical
  resolutions: `docs/runbooks/rstrat_wave2_p1_packages.md`. The 2026-07-29
  follow-up is the current correctness review and supersedes approval language.
- **Arithmetic verification.** All 12 sleeves pass the shared reconciliation harness
  (`tests/unit/research/test_weights_returns_consistency.py`, 31 tests, both
  `uv run pytest` and `.venv/bin/python -m pytest` modes) — every sleeve
  reruns byte-identical on its synthetic fixture. This does not test PIT timing,
  execution feasibility, failed-fit semantics, or runtime promotion validation.
  Discovery count: 37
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
  a hypothetical). `rstrat_scaled_ew_book` keeps weights/returns on the sleeve's
  own panel and equal-splits `w[t]` over it, but currently selects constituents
  using same-day return availability. It therefore reconciles arithmetically
  while violating the declared `t-1` membership clock (RSTRAT-028). It computes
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
- **`vwap_pressure`'s absent-day convention is a known audit issue.** Every
  other carried-book sleeve in this wave
  treats "book computed to empty this refit" as a valid flat day (0 weights,
  0 return, per the reference-sleeve convention). `vwap_pressure` instead
  emits **no weights row and no return row at all** when fewer than
  `MIN_SURVIVORS = 20` names clear its LOUD ≥80%-of-63-bar
  finite-and-positive vwap coverage floor on a refit — an explicitly
  *different* convention. Skipping the row omits flattening/re-entry turnover
  from the cost model and changes the scored sample. Fail the run on invalid
  coverage or emit an explicit flat decision; see RSTRAT-033.
- **DTW's current neighbor exclusion is insufficient.** `e_max <- i - 5`
  prevents a future label but still lets the newest candidate's features and
  label overlap the current query. With the present 20-bar query and 5-bar
  label, full separation requires `e <= i - 25`. The query also includes the
  same-day row under the declared `t-1` clock. See RSTRAT-028/RSTRAT-036.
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
  nulls are `cost_bps = 0.0`, although the equal-weight implementation currently
  rebalances and therefore needs a corrected turnover convention. `net_t =
  gross_t − turnover_t × cost_bps / 1e4`.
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
- **Output validation and precision (2026-09-14).** Both shared writers use
  `digits=NA`. They reject invalid lengths/dates, non-finite values and invalid
  ticker keys before opening the output. Flat books serialize as `{}`. The
  runner validates fresh per-invocation artifacts before publishing them, so
  exit-zero/no-write cannot reuse an old result. A finite all-zero result can
  still hide an upstream failed fit; writer validation does not establish model
  health, economic book validity or PIT execution.
- **`roster.toml`** is the sidecar manifest (see `sibyl.research.rstrat_roster`)
  — fail-closed on an unknown `kind`/`book`/`pit_confidence` value or an
  unknown field (typo protection), fail-open (pre-registered defaults) on a
  missing file or an unlisted sleeve. `kind="strategy"` is the only
  promotion-eligible value; `kind="null"`/`"meta"` measure but never promote.
- **Frozen nulls never promote, never get culled.** `null_equal_weight` /
  `null_shuffled` are permanently `kind="null"` in `roster.toml`; they remain
  active leaderboard entries, but the per-run rstrat PSR currently still uses
  `n_trials=1`. The retire CLI's own `kind` guard (a real code check —
  `retire()` resolves the roster row first and returns immediately, before
  touching the file/tournament/queue, on any `kind != "strategy"` row) and
  the promotion pre-filter both key off `kind`, so neither path ever touches
  them.
- **Retire CLI evidence bar (pre-registered): 8 consecutive scored rounds with
  PSR < 0.30.** That threshold check is a separate concern from the `kind`
  guard above — `scripts/retire_r_strategy.py` doesn't verify the bar itself,
  it's an operator judgment call the CLI executes on once a `kind="strategy"`
  row clears the guard. It never writes to `strategy_trials`; that append-only
  record currently is not the trial count used by the weekly rstrat PSR.
- **Loud failure is the contract.** A missing package or a data error MUST exit
  non-zero — never write a degenerate series and exit 0 (that masquerades as a
  no-edge strategy the PSR scorer can't distinguish). `run_r_strategy` special-cases
  `"there is no package called"` into an explicit "missing R package" error.
  Many current scripts violate this requirement through broad fit/API catches.
- **`MIN_SCOREABLE_RETURNS = 2`** (`r_strategy_runner.py`) — a run with fewer
  returns is treated as *no signal* (round skipped), distinct from *failure*. An
  empty output file is valid only for a genuine no-signal/warm-up result, not a
  data, schema, package, or fit failure.
- **PIT discipline is the requirement, not the current verdict.** Every weight
  dated *t* must use only data through *t-1* under the documented convention.
  `date <= as_of` prevents post-cutoff reads but does not by itself prove
  historical membership, session adjacency, or decision-time correctness.
- **The halt-gap guard is an incomplete heuristic.** Shared return loaders drop
  gaps longer than five calendar days, but this is not an exchange calendar and
  accepts missing weekdays. Quantile/IBS bypass the shared path, and OHLCV range
  signals have no equivalent gap check. See RSTRAT-003/RSTRAT-037.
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
  P1 Status subsection above). A top-level missing package skips that strategy's
  round loudly. Internal fit/API/data failures are still broadly caught by many
  sleeves and can degrade to scoreable zero or stale output; see
  RSTRAT-005/RSTRAT-032.
  Verify with [`scripts/verify_r_worker_libs.py`](../scripts/verify_r_worker_libs.py).
- **`nanoparquet`, not `arrow`.** `arrow`'s libarrow C++ source build is a fragile
  20–30 min provision on a fresh host; `nanoparquet` (pure C) reads the
  pyarrow-written price parquets in seconds. Do not reintroduce `arrow`.
- **Price cache is the input SoT** — `data/equities/prices/<TICKER>.parquet`
  (the `EquityDataStore` layout: `date, open, high, low, close, volume, vwap`).
  Absent on the mac dev box (0 files); populated on gmk. To dry-run locally you
  must ingest the equities price cache first.
- **`--skip-promote` is a compatibility no-op.** Automatic R promotion is
  always refused. The legacy command is not read-only: it still writes
  tournament rounds/state, leaderboard metadata, returns, and snapshots.
- **Adding a strategy:** drop `<name>.R` in this dir, `source("_common.R")`, obey
  `CONTRACT.md`, add its package to `install_r_worker_deps.sh` + the CONTRACT table.
  `discover_strategies()` picks it up automatically on the next weekly run — no
  Python change needed. Prefix helper files with `_` to exclude them.

## See Also

- [`CONTRACT.md`](CONTRACT.md) — the strategy wire contract (invocation, output, rules)
- [2026-09-14 correctness review](../docs/audits/2026-09-14-r-strategy-correctness-review.md) — draft fixes, complete file coverage and remaining research gaps
- [2026-07-29 follow-up audit](../docs/audits/2026-07-29-r-strategy-suite-followup.md) — durable finding IDs and unresolved systemic blockers
- `src/sibyl/research/r_strategy_runner.py` — the loud-fail subprocess adapter
- `scripts/run_r_strategies.py` — the weekly legacy orchestrator (discover → score → record; automatic promotion refused)
- `src/sibyl/research/strategy_tournament.py` — PSR/DSR `StrategyTournament`
- `deploy/systemd-user/sibyl-r-strategies.{service,timer}` — the weekly driver
- `scripts/install_r_worker_deps.sh` · `scripts/verify_r_worker_libs.py` — R package provisioning
- `docs/adr/021-measurement-first-flywheel.md` — why "shadow promotion" routes no capital
