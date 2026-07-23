# R-Strategy Suite Wave 2 — Design

**Date:** 2026-07-23
**Status:** DRAFT — pending operator review
**Predecessors:** wave-1 (#1411), remediation (#1419/#1420), consolidation (#1423/#1424), README/CONTRACT (`r_strategies/`)
**Inputs:** 5-subsystem recon (origin/main-pinned), expert-panel consult ×2 (meta-layer: 5 legs; plan critique: 4 legs)

## 1. Context

Wave 1 shipped 26 self-contained R sleeves scored weekly into the `rstrat`
PSR/DSR `StrategyTournament`, with auto-promotion to a research-only
`shadow_production` label. The suite is live on gmk and post-consolidation PSRs
are bit-identical (behavior-preservation proof). Wave 2 expands along four
operator-chosen workstreams: (a) breadth (panel backlog + volume sleeves),
(b) new data families, (c) an ensemble/meta-layer, (d) culling + a real
promotion path (paper-capital consumer).

### 1.1 Recon findings that reshape the plan

The origin/main recon found the **shadow gate has never been passable** — two
independent latent blockers, plus a dead label:

- **B1 — `pred_std` guard misfire.** `score_round_for_strategy_pnl` stores
  daily-return vol (~0.005–0.02) in `RoundResult.pred_std`; the inherited
  `is_auto_promotable` degeneracy guard rejects `pred_std < 0.05` — a floor
  tuned for prediction-*probability* std. Every healthy rstrat sleeve is
  rejected as a "hollow expert."
- **B2 — model_id prefix mismatch.** `_ensure_registry_entry` registers
  `rstrat_<name>`; `auto_promote_eligible` promotes the bare stem →
  `no_registered_artifact` hard-fail.
- **B3 — dead label.** Nothing reads a `rstrat` `shadow_production` label
  (not `_KNOWN_DOMAINS`, not `_VALID_DOMAINS`, no order path).
- **Ghost challengers.** Deleting a `.R` file leaves its challenger
  `active=True` in tournament state forever — stale leaderboard rows AND a
  permanently inflated `n_active` → `_effective_n_trials` for everyone.
  `prune_underperformers` is inert for rstrat (no baseline challenger;
  `STATIC_BASELINE_RELIABLE` unset).
- **Compute wall.** Sequential runner ceiling = 25200s ÷ 900s = 28 scripts;
  we run 26. `copula_pairs` already times out under deploy-storm contention.

### 1.2 Panel verdicts adopted (operator-confirmed 2026-07-23)

1. **Phase 0 before breadth** — fix the instrument, then feed it.
2. **Cull + autopsy** (not auto same-theme replace) — successor needs a new
   hypothesis delta; theme closed after 2 failed attempts.
3. **Weights contract v2, same-run emission + CI reconciliation gate** —
   promotion requires weights emission; incremental retrofit.
4. **Separate per-asset-class tournaments** (`rstrat_crypto`,
   `rstrat_futures`); cross-domain composition only at the meta layer.
5. **Meta-layer = HRP-over-all 27th entrant on vintage snapshots** + 1/n null
   co-entrant; both promotion-ineligible; PIT top-k deferred ≥6 months of
   vintages.

## 2. Goals / Non-goals

**Goals**
- Make the rstrat promotion gate real (passable, pre-registered, honest) and
  give promotion a consequence: execution on the Alpaca **paper** account with
  isolated per-sleeve NAV.
- Grow breadth to ~35 *scoring* sleeves (40+ ever-tried) without breaking the
  weekly budget or the DSR accounting.
- Introduce an ensemble entrant without code-evolution look-ahead.
- Open two new data families cheaply (volume now, cross-asset next) and two
  expensive ones honestly (fundamentals/macro behind vintage discipline).

**Non-goals**
- No live capital. The paper consumer sits INSIDE the research honesty regime;
  `shadow_production` never becomes a live router (ADR-021/ADR-005 boundary
  unchanged; live requires operator sign-off through the separate mandatory
  live gate).
- No PIT top-k meta-selection this wave.
- No full ALFRED mirror; no bitemporal fundamentals vendor.

## 3. Phase 0 — Fix the instrument

Everything here is a prerequisite for honest wave-2 numbers.

### 3.1 Promotion-gate fixes
- **B1:** `StrategyTournament` overrides the degeneracy guard — either stop
  populating `pred_std` with return-vol (pass `None`, the guard fail-opens) or
  add a PnL-appropriate min-vol floor (e.g. annualized vol ≥ 1% to reject
  literally-flat series). Decision: **override with a PnL-specific floor**
  (`MIN_RETURN_VOL_ANN = 0.01`) — keeps the degenerate-series protection, at
  the right scale.
- **B2:** promote by `strategy_model_id(name)` (`rstrat_<name>`) — align
  `challenger_name` ↔ registry `model_id` at the `auto_promote_eligible` call
  (StrategyTournament passes a `model_id_fn`).
- **B3:** stays closed by Phase 3 (the consumer). Until then promotion is
  measured-but-inert, which is fine — the label flip is now at least *reachable*
  and logged.

### 3.2 Written shadow-gate spec (pre-registered)
One doc section (this file is the registration): promotion to
`shadow_production` requires ALL of —
- mean PSR ≥ baseline + 0.02 (existing),
- consecutive-lead streak ≥ 4 weekly rounds (existing),
- DSR ≥ 0.6 at the roster-sized `n_trials` (existing),
- **NEW:** returns scored **net of the declared cost model** (§3.5),
- **NEW:** sleeve emits contract-v2 weights (§5.1) and passes the
  weights↔returns CI reconciliation,
- **NEW:** `pit_confidence: high` (fundamentals/macro sleeves are capped at
  `medium` until the vintage audit passes — §8.3).

De-promotion (pre-registered, observe-then-operator per ADR-005): paper-NAV
Sharpe < 50% of the promotion-window backtest Sharpe over 8 consecutive weekly
observations → auto-demote label back to `experimental` + ops ticket. The
demotion flips only the label; the paper book is flattened by the operator, not
automatically.

### 3.3 Roster hygiene
- **Run-set/trial-set split.** `n_trials` becomes the count of strategies
  *ever tried* (persist via the existing PG `strategy_trials` table —
  `register_seed_trial` per sleeve at first registration; leaderboard
  `_effective_n_trials` reads max(current-roster, ever-tried count)). Culling
  never decrements it.
- **Cull now (dud amnesty, one-time operator decision):**
  `pca_residual_reversal` (0.093), `wavelet_multiscale_trend` (0.118),
  `threshold_ar_router` (0.183) → `r_strategies/retired/` + explicit
  `deactivate_challenger`. These predate the §6 evidence bar (which governs
  all future culls); each still gets a theme-autopsy ticket (§6).
- **Ghost reconciliation:** after `discover_strategies`, `run()` deactivates
  any active state challenger absent from disk (logged, idempotent).
- **Frozen nulls:** `null_equal_weight.R` (equal-weight buy-hold of the
  universe) and `null_shuffled.R` (block-shuffled returns) — discoverable like
  any entrant, permanently non-cullable and promotion-ineligible (flagged
  `kind: null` in a new sidecar manifest `r_strategies/roster.toml`). They
  anchor the DSR and expose benchmark mis-specification (a bull-tape reward
  shows up as the null ranking high).

### 3.4 Runner scale-out
- **Parallel workers:** `run_r_strategies.py` gains `--workers N` (default 4 on
  gmk) using a process pool over the per-strategy subprocess calls; each R
  sleeve's internal `mclapply` respects `SIBYL_RSTRAT_CORES` = cores/workers to
  avoid oversubscription.
- **Timeout tiers:** `roster.toml` per-sleeve `timeout_s` (default 900; heavy
  class 1800 for MSGARCH/rEDM-type fits). `TimeoutStartSec` resized 25200 →
  21600 (6h) — sized for the parallel model: 40 sleeves ÷ 4 workers with the
  1800s heavy tier fully hung ≈ 18000s worst case + headroom. (The old 25200
  was sized for 26 sequential; 40 sequential would need 36000+ — parallelism
  is what keeps the unit budget sane.)
- **Scored-vs-skipped protocol (pre-registered):** a timeout/failure week
  records NO round for that sleeve (existing semantics — skipped, never zero)
  and does NOT break a promotion streak (streak requires 4 *consecutive scored*
  rounds with leads; an unscored week pauses, a scored losing week resets).
  Two consecutive unscored weeks → ops ticket.

### 3.5 Scoring honesty
- **Cost model in scoring:** sleeves keep emitting gross daily returns; the
  scorer applies a standardized cost debit = `turnover_t × cost_bps` where
  turnover comes from the v2 weights file when present (Σ|Δw|/2 daily), else a
  pre-registered per-sleeve default (`cost_bps = 5` for xsec books, 2 for
  timing books; registered in `roster.toml`). PSR/DSR/leaderboard/gate all use
  NET. Rationale: keeps R sleeves simple and the cost model centrally auditable
  (mirrors the options sleeves' "per-side cost debit is the sole spread model").
- **Vintage snapshots (start immediately):** every weekly run, after all
  sleeves finish, copy `data/research/r_strategy_returns/*.jsonl` →
  `data/research/r_strategy_returns/snapshots/asof=<run-date>/` (append-only,
  never rewritten). Consumers: the meta entrant (§7), the code-evolution
  honesty audit, and any future PIT top-k.
- **Determinism:** every sleeve `set.seed(fixed_seed + as_of_epoch)`;
  `install_r_worker_deps.sh` gains a CRAN snapshot-date pin
  (Posit Public Package Manager dated URL) so version pins resolve identically
  on any future host; data-dir content manifest (ticker count + max date +
  file-count hash) logged per run.

## 4. Phase 1 — Breadth

### 4.1 The 9 backlog sleeves (package-risk-gated)
| Sleeve | Package | Risk note |
|---|---|---|
| SSA trend | `Rssa` | pure-R fallback path; do NOT add fftw system dep |
| GAS higher-moment | `GAS` | RcppArmadillo compile, maintained |
| Markov-switching GARCH | `MSGARCH` | heavy compile; timeout tier 1800s |
| EMD multiscale | **base `EMD`** | NOT `Rlibeemd` (GSL ABI trap) |
| ICA residual | `fastICA` | safest of the nine |
| DTW pattern | `dtwclust` | archival churn history — verify CRAN status pre-pin |
| Vine copula xsec | `VineCopula` | no GSL needed; kdecopula tail |
| Empirical dynamic modeling | `rEDM` | HIGHEST archival risk (depmixS4-class); pin known-good, pre-register the swap protocol |
| Range-based vol timing | none | Parkinson/Rogers-Satchell/Yang-Zhang as `_common.R` helpers next to `rstrat_gk_var` |

Gate before building: one-shot CRAN status check for the 6 risky packages;
vendored tarballs land in the provisioning story if any look shaky.

### 4.2 Volume/microstructure sleeves (~4, zero new ingestion)
From the unused `volume` (and, where present, `vwap`) columns:
- `amihud_illiquidity_xsec.R` — illiquidity-premium tilt (base R)
- `volume_price_confirm.R` — OBV/volume-trend confirmation timing (base R)
- `dollar_volume_reversal.R` — reversal conditioned on abnormal dollar volume
- `vwap_pressure.R` — close-vs-VWAP intrabar pressure (only where vwap
  coverage is real; loader must surface vwap — `rstrat_load_ohlcv` currently
  ignores it, needs a v2 signature)

All Phase-1 sleeves are contract-v2 (emit weights) from day one. Split/dividend
adjustment status of the price cache is audited before the volume sleeves ship
(raw-bar splits would fabricate volume/price signals).

### 4.3 Universe-survivorship audit (panel "missing item")
One-shot audit of the 455-ticker cache: membership as-of vs delisted coverage.
Wave-1's `rstrat_cap_by_history` fixed *selection-level* PIT, but the cache
itself is survivor-shaped (Alpaca actives). Outcome = a documented bias note in
the README at minimum; ingestion of delisted names is OUT of wave-2 scope but
the bias must be stated on every leaderboard artifact (`universe: survivor`).

## 5. Contract v2 (weights)

### 5.1 Wire contract additions
```
Rscript <s>.R --as-of D --data-dir P --out returns.jsonl [--weights-out weights.jsonl]
```
- `weights.jsonl`: one line per rebalance date:
  `{"date": "...", "weights": {"TICKER": w, ...}}`
- **Semantics:** `weights[t]` = the target book to HOLD over `t+1` (decided on
  information through `t`). `return[t+1]` in `returns.jsonl` MUST equal
  `Σ w_i[t] × r_i[t+1]` (gross) — same signal vector, one pass, emitted
  together.
- **Exposure convention:** dollar-neutral books Σ|w|=1 (existing
  `rstrat_neutralize_weights`); long-only timing books Σw ∈ [0,1]. Declared
  per-sleeve in `roster.toml` (`book: neutral|long_only`).
- `_common.R` gains `rstrat_write_weights()` (mirrors `rstrat_write_returns`).

### 5.2 CI reconciliation gate
`tests/unit/research/test_weights_returns_consistency.py`: for each
weights-emitting sleeve (on the synthetic panel fixture), simulate
`Σ w[t]·r[t+1]` and assert equality with the emitted gross returns to 1e-9
rel tolerance. Promotion-eligibility requires the sleeve to be in the
reconciled set. Existing 26 sleeves retrofit incrementally; un-retrofitted
sleeves keep scoring but cannot promote.

## 6. Phase 2a — Cull + autopsy machinery

- **Evidence bar (pre-registered):** 8 consecutive *scored* rounds with
  PSR < 0.30, minimum 8 rounds of history → retire.
- **Mechanics:** move script → `r_strategies/retired/` (glob no longer finds
  it), `deactivate_challenger`, `strategy_trials` row remains forever,
  leaderboard artifact stamps `retired: <date>`.
- **Autopsy ticket:** enqueue `ResearchQueue` kind `AUDIT` (payload
  `{origin: "rstrat_cull", strategy, theme, final_psr, rounds, verdict_required:
  ["abandon","mutate","successor"]}`) with caller-side dedup via the
  `PgDedupStore` pattern (`rstrat_cull:<name>:<date>`). No new ticket kind — no
  DB migration needed (the RETRAIN-kind CHECK drift is a known trap; avoid it).
- **Theme budget:** `roster.toml` carries `theme:` per sleeve; a theme with 2
  retirements and no autopsy-approved successor is CLOSED (new sleeves in that
  theme rejected in review). Successor tickets must state the hypothesis delta.
- Consumers are human/agent — the ticket does not auto-generate code (no
  codegen consumer exists; that stays deliberate).

## 7. Phase 2b — Meta-layer

- `meta_hrp_all.R` + `meta_null_1n.R`, discovered like any sleeve but flagged
  `kind: meta` in `roster.toml` → **promotion-ineligible**, and the runner
  executes metas in a **second phase after** all base sleeves complete
  (explicit two-phase, not glob order).
- **Inputs:** ONLY `snapshots/asof=<prev-run>/` (strict code-PIT). Refuse to
  run (loud, non-zero) if the snapshot dir is missing; per-constituent
  freshness check (max date within tolerance of snapshot as-of) — a stale
  constituent is EXCLUDED and logged, never silently mixed.
- **Estimation:** trailing 252d window (fixed a priori); Ledoit-Wolf
  shrinkage; variance
  floor (ann. vol clamped ≥ 2%) so near-flat duds can't soak inverse-variance
  weight; constituents need ≥ 60 overlapping non-zero returns else weight 0;
  intersection-of-dates alignment (no forward-fill); a sleeve exists only from
  its first snapshot appearance (new-entrant bias dissolves by construction).
- **Weights:** long-only over constituents, Σw=1, per-constituent cap 20%,
  weekly rebalance. Fixed a priori — every knob above is registered here and
  not tuned on tournament PSR.
- **Accounting:** both metas count in `n_trials`. Leaderboard artifact reports
  N_eff = (Σλ)²/Σλ² of the constituent correlation matrix next to the meta's
  PSR (26 price-only sleeves ≈ 5–8 effective bets; the honest framing is
  insurance, not alpha multiplication). Success criterion: HRP-meta beats
  the 1/n-meta AND the best single constituent on DSR — else it's
  diversification arithmetic, documented as such.

## 8. Phase 3 — Paper-capital consumer

Composition of existing infra; no new execution engine.

### 8.1 Bridge (weekly, after the tournament run)
1. Read promoted sleeve set = registry `shadow_production` ∩ `kind: strategy`
   ∩ weights-reconciled. (Registry semantics: `promote` demotes the prior
   `(domain, shadow_production)` holder — cardinality is 0–1 per domain by
   construction. If wave-2 ever wants multiple concurrent paper sleeves, that
   is a registry-semantics change, out of scope here.)
2. For each: latest `weights.jsonl` line → target book at the pre-registered
   per-sleeve capital base (`CAPITAL_BASE_CENTS = 1_000_000`, $10k — the
   shared cross-sleeve risk unit).
3. `plan_orders(target_weights, positions, prices, capital, allow_fractional=
   True, closeout_outside_universe=False)` — additive mode on the shared
   Alpaca paper account (never touches foreign positions).
4. Own place loop (the Festina CLI loop asserts int qty — cannot reuse):
   Decimal qty orders via `AlpacaClient.place_order`, idempotency via
   `OrderLedger` + `idempotency_key(run_id, ticker, side)`, dedicated ledger
   file `data/rstrat_order_ledger.json`. Only successful placements recorded.
5. Every placement/fill appended to a strategy-tagged trade log
   `data/rstrat_trades.jsonl` (mirror `options_trade_log.append_trade_log_entry`
   — this is the NAV source; `get_fills` is NOT used because it truncates
   fractional quantities).

### 8.2 Sleeve NAV + measurement
- Replay `data/rstrat_trades.jsonl` per strategy into cash+position state
  (adapt `OptionsSleeveLedger` for equity legs, ×1 multiplier, fractional qty
  as exact Decimal→cents at mark). NAV = base + cash + Σ(qty × close-mark).
  Unmarkable day → withhold the point (never fabricate).
- Daily oneshot (mirror `write_options_sleeve_returns.run_once` +
  `sibyl-options-sleeves.timer` cadence): replay → mark → NAV history →
  returns JSONL → `persist_strategy_series_point(domain="rstrat",
  metric_kind="psr", sim=True)`.
- **Gate change:** add `"rstrat"` to `scoreboard.STRATEGY_DOMAINS` AND
  `manifest.VALID_DOMAINS` (drift-tested against each other); promoted sleeves
  get manifest rows (fail-closed pre-registration, same as options sleeves).
- MIN_OBSERVATIONS=30 stays — ~6 weeks of dailies before the first published
  paper PSR; the §3.2 de-promotion clock starts at first published point.

### 8.3 Safety rails
- **Weight-shift halt:** bridge refuses to execute if Σ|Δw| vs last executed
  book > 1.0 (a full flip) or any |w| > 0.35 or any non-finite — halts + ops
  ticket (guards NaN/Inf escaping R).
- **Kill criteria:** promoted sleeves get `kill_criteria.evaluate_kill` rows
  (observe-only, operator-gated — unchanged ADR-023 §3-D4 posture).
- **Boundary statement (normative):** the consumer reads `shadow_production`
  ONLY for `domain="rstrat"` and ONLY routes to `paper=True` Alpaca. It is
  structurally incapable of live routing (no live client constructor in the
  module); live promotion remains the separate operator-mandatory gate.
- Alpaca $1-minimum-notional dropouts are logged per order and surfaced in the
  weekly bridge report (a book of many tiny weights silently executing as
  nothing is the Gemini trap).

## 9. Phase 4 — Cross-asset

- **Separate tournaments:** `StrategyTournament(domain="rstrat_crypto")`,
  `(domain="rstrat_futures")` — own state files, own leaderboards, own
  `n_trials`, own runner invocations (same script, `--domain` arg + per-domain
  `--data-dir` + per-domain sleeve subdirs `r_strategies/crypto/`,
  `r_strategies/futures/`).
- **New loaders in `_common.R`:** `rstrat_load_crypto` (reads
  `data/crypto/<ASSET>_1d.parquet`, `timestamp` col, **max_gap_days=2** —
  24/7 market), `rstrat_load_futures` (reads
  `data/futures/<ROOT>_continuous.parquet`, `observation_date` +
  `adjusted_settle_cents`, **cents→float conversion at the boundary**,
  max_gap_days=5). Same PIT + bar-sanity + NULL-on-corrupt contract.
- **Known substrate limits (documented, accepted):** futures parquet is
  vendor-back-adjusted (`raw==adjusted`), no roll metadata — momentum-class
  sleeves only; VX/VXM excluded (^VIX spot proxy). Crypto universe = the
  assets with populated 1d parquet on gmk.
- Initial rosters small (3–5 sleeves each: TSMOM, carry/funding tilt, xsec
  momentum for crypto; TSMOM + curve for futures) — the point of Phase 4 is
  the *rails* (loaders, domains, per-domain DSR), not immediate breadth.

## 10. Phase 5 — Fundamentals/macro (vintage-disciplined)

- **Macro:** new `alfred_fetcher` — same 26 series via FRED API
  `realtime_start/realtime_end` vintage params → `data/macro_vintages/`
  parquet keyed `(series, obs_date, vintage_date)`. A pre-registered
  release-lag table is the fallback for any series where vintage fetch is
  unavailable. Poison explicitly banned: current-revision-as-PIT.
- **Fundamentals:** turn ON `SIBYL_PIT_FUNDAMENTALS` for the rstrat data path
  + re-ingest so parquet carries `available_date` (#1213 machinery already
  built); belt-and-suspenders lag floor `max(available_date, period_end+45d)`.
- **`_common.R`:** `rstrat_load_vintage(series, as_of)` enforces
  `vintage_date <= as_of` exactly as prices enforce `date <= as_of`. No
  vintage column → loader refuses (loud).
- **Promotion cap:** sleeves consuming these families carry
  `pit_confidence: medium` in `roster.toml` → shadow-gate ineligible until a
  one-shot vintage audit (spot-check N series/filings against first-print
  truth) upgrades the family to `high`.

## 11. Sequencing & dependencies

```
Phase 0 (instrument) ──► Phase 1 (breadth) ──► Phase 2a (cull) ─► Phase 2b (meta)
        │                                                            
        └──► Phase 3 (paper rails; needs §3.2 gate + §5 weights) ──► first promotion consumes it
Phase 4 (cross-asset) — independent after Phase 0; parallelizable with 2/3
Phase 5 (fundamentals/macro) — last; needs vintage ingestion + audit
```

Each phase is a separate SDD plan + PR train; Phase 0 and Phase 1 are the
immediate arc. Vintage snapshots (§3.5) start in Phase 0 so Phase 2b has
history when it lands.

## 12. Testing

- Phase 0: unit tests for gate override (PnL floor), model_id alignment,
  ghost reconciliation, parallel runner (worker pool, per-sleeve timeout
  tiers), trial-ledger permanence (cull → n_trials unchanged), snapshot
  writer (append-only, never rewrites).
- Contract v2: the §5.2 reconciliation test on the synthetic panel; weights
  schema validation; turnover→cost debit unit tests.
- Meta: snapshot-only input enforcement (missing dir → non-zero exit), stale
  constituent exclusion, variance floor, N_eff computation.
- Bridge: pure-planner tests reuse `plan_orders`' existing suite; place-loop
  idempotency (re-run places nothing), weight-shift halt triggers, fractional
  trade-log replay NAV vs hand-computed, STRATEGY_DOMAINS/manifest drift test
  extension.
- Loaders: crypto gap guard (2d), futures cents conversion, vintage
  enforcement (`vintage_date > as_of` row invisible).
- Live verification on gmk per phase (the wave-1 discipline: PSR
  regression-compare before/after runner changes).

## 13. Risks (accepted)

- **Survivor-shaped universe** — stated on artifacts, not fixed this wave.
- **rEDM/dtwclust archival** — pinned + swap protocol pre-registered; a dead
  package skips its sleeve loudly.
- **Paper-NAV ≠ backtest** even when honest (costs, fills, minimum-notional):
  expected; that's what the de-promotion rule measures. The failure mode we
  guard against is *silent* divergence, not divergence itself.
- **DSR conservatism** from permanent trials: intentional (honesty over
  sensitivity); soft ceiling ~60 trials per domain noted — separate domains
  (Phase 4) keep each counter small.
