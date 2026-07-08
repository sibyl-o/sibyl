# Design Spec — Make the Flywheel Turn on Fast-Feedback Domains

**Date:** 2026-07-04
**Status:** GRADUATED to ADR-023 (2026-07-08) — docs/adr/023-flywheel-fast-domain-honesty-layer.md is the binding record; this spec is the design history.
**Scope:** crypto / options / futures (fast-feedback). Equities/Festina/sports out of scope except where they share the transmission plumbing.
**Grounded in:** 9-dimension code audit (2026-07-04) + 6/7-leg expert-panel consult.

---

## 1. Problem & Intent

Sibyl's "learning flywheel" — generate candidate strategies/models → measure over time → promote what works → measure again — does **not physically turn** today for the fast domains. The generative and measurement arcs are strong; the **actuation** arc is inert (a promoted winner flips a DB label no order path reads = $0 by construction), and per-strategy PnL is **unmeasurable** because ~15 already-built OCaml options strategies share one Alpaca paper account and one commingled equity curve.

The operator wants to **force the trials now**: seed the flywheel with the strategies already written but dormant, build out the 36 idea-only options research items, and get the heavily-built Bayesian/R stack earning its keep — concentrating on domains where a data point takes **days-to-weeks** (crypto/options/futures), not the 6–12 months equities needs. Hard constraint: **no half-measures, no placeholders, no unfalsifiable claims.** Data/API/tooling may be acquired as needed.

**Design thesis (validated by panel):** do not hand-code more sophistication. Close the loop so it turns, make improvement *causable and observable*, seed the existing sophistication into measured experimentation, and wrap the whole thing in a statistical-honesty layer so 15 seeded strategies + a garden of forking paths cannot p-hack themselves. Sophistication becomes an **output** the loop promotes, not an input.

## 2. Current-State Ground Truth (condensed)

- **GENERATE:** closed for *features* (equities-only challenger tournament); no strategy generator. `StrategyTournament` (PSR/DSR/CVaR) scores whole strategies but is starved of candidates (6 hand-authored R scripts + futures TSMOM). `src/sibyl/research/strategy_tournament.py:116-260`.
- **MEASURE:** strong. `AlphaEventLedger` → `ScoreboardSubscriber` → `model_performance_series` (PG SoT). 6 domains forecast-skill + futures PSR + CSP expectancy. Gaps: no "is-it-improving" analytic; economics blind; funding-harvest (8h, fastest clock) writes nothing. `src/sibyl/monitoring/scoreboard.py`.
- **ACTUATE (weak link):** only mlb/nhl/nfl follow the registry via `model_dir="@production"` (`cli/factory.py:473-501`). Equities/crypto/weather hard-pinned. `get_production()` (`models/registry.py:221`) resolves only `status=="production"`; `shadow_production` is resolvable by **nothing** → auto-promote-to-shadow inert everywhere.
- **OPTIONS blocker:** ~15 OCaml strategies fully implemented (`ocaml/bin/main.ml:724-801`; 5 wired, ~10 gated behind the ADR-002 allowlist at `main.ml:475`). All share ONE Alpaca account + ONE checkpoint via `OptionsOrderProxy` (`src/sibyl/execution/options_proxy.py`) → single commingled curve → **no per-strategy attribution.** Full pricing stack (BS/SVI/SABR/Heston/RoughHeston/Bates/BAW) drives zero orders.
- **BAYESIAN/R half-activated:** crypto posterior computed-then-**discarded** (`domains/crypto/model.py:1080-1113`); Stan frozen-v1; online update only 3 slow domains; `StrategyTournament` has PSR but no allocator; `r_bridge` (EVT/copula/GARCH) advisory-only.
- **Feedback speed:** offline backtest/replay INSTANT but idle (`domains/crypto/backtest.py`, `scripts/eval_crypto_dist_v1.py` — already killed `dist_v1`; `backtesting/lob_replay.py`) > crypto live ~1–2wk > futures PSR ~6wk > CSP ~8wk.

## 3. Design Principles

1. **Measurement-first, but actuation is the true prerequisite.** "Improvement over time" needs both a trend view (to *see* it) and a closed transmission (to *cause* it).
2. **Fail fast offline before spending live wall-clock.** The leakage-safe walk-forward gate is the front door.
3. **Sophistication is an output.** Seed existing strategies; let measurement + promotion surface winners.
4. **Honesty layer is first-class, not a footnote.** Pre-registration, global `n_trials`, holdouts, per-strategy benchmark+costs, a 1/N control portfolio as falsification backstop.
5. **Bounded units.** Each phase is independently understandable, testable, and reversible; each communicates through a well-defined interface (a returns ledger, a registry sentinel, a scoreboard series).

## 4. Architecture Overview

```
                         ┌─────────────────────────────────────────────┐
   OCaml strats ──order_request(strategy_id)──►  OptionsOrderProxy ─────┼─► Alpaca paper (ONE acct)
   Python strats ─Signal(strategy_id)──────────►  paper executors  ─────┤
   R strats ─────returns.jsonl─────────────────►                        │
                                                                         ▼
                                            ┌──────────────────────────────────┐
                                            │  KEYSTONE: Sleeve-NAV attribution │  (generalize festina/sleeve_nav.py)
                                            │  fills×strategy_id + mark-to-model│  → per-strategy returns.jsonl
                                            └──────────────────────────────────┘
                                                          │
                         ┌────────────────────────────────┼───────────────────────────────┐
                         ▼                                 ▼                                ▼
                 StrategyTournament            model_performance_series (PG)        Honesty layer
                 (PSR/DSR/expectancy)          + paired improvement test            (manifest, n_trials,
                         │                      + measurement_health                 benchmark+costs, 1/N ctrl)
                         ▼
                 registry.promote(status)  ──►  @shadow sentinel (per-tick resolve) ──► shadow paper sleeve
                         ▲                                                                     │
                         └──────────────── offline fail-fast GATE (walk-forward, fees) ◄───────┘
```

Two clocks feed this: **offline** (instant, gate) and **live paper** (8h funding → 3–14d crypto → weeks futures/options).

## 5. Phases

Each phase lists: **Purpose · Components · Interface · Exit criteria (verification)**. Phases 0–5 are the ~10-day core; 6–8 are deferred; the funding side-quest runs in parallel.

### Phase 0 — Sleeve-NAV Attribution (KEYSTONE)
- **Purpose:** per-strategy isolated PnL on the single shared Alpaca paper account. Unblocks options attribution *and* the `@shadow` A/B.
- **Components:** generalize `src/sibyl/trading/festina/sleeve_nav.py` into a domain-agnostic `StrategySleeveLedger` keyed by `strategy_id`. Every order carries `strategy_id` (stamp on `client_order_id` prefix in `OptionsOrderProxy` and Python paper executors). Reconstruct NAV from `get_fills` filtered by tag + **mark-to-model** for open positions between fills (Greeks/theta from `pricing/bs.py` and the OCaml stack). Emit a per-strategy `returns.jsonl` in the R-strategy `CONTRACT.md` shape.
- **Interface:** `returns.jsonl` per strategy (the same contract `scripts/run_r_strategies.py` already consumes) → `score_round_for_strategy_pnl` / `persist_strategy_series_point(domain, metric_kind)`.
- **Exit criteria:** two OCaml strategies trading the shared account produce two **distinct, correct** equity curves in `model_performance_series`; a hand-computed reconciliation matches the ledger to the cent (per [[feedback_diagnose_hard_evidence_over_logs]] — verify against hard state, not logs).

### Phase 1 — Close Transmission (`@shadow` via per-tick resolution)
- **Purpose:** a promoted challenger actually trades on paper; the inert shadow label becomes a real measured A/B.
- **Components:** add `@shadow` to the model-dir sentinel set in `cli/factory.py:_resolve_model_dir`; resolve `get_shadow_production()` from `models/registry.py`. **Per-tick resolution** (re-resolve on each decision tick, mirroring how sports `@production` works) — NOT restart-on-promotion (restart orphans mid-position orders). `pg_notify` on `registry.promote` (`registry.py:200`) only as a wake-from-sleep hint. Add a reconciliation assertion: *when status flips, the next emitted order uses the new model.*
- **Interface:** a paper config sets `model_dir="@shadow"`; the shadow sleeve (Phase 0) isolates its NAV.
- **Exit criteria:** flip a shadow label on an already-accruing strategy (R/TSMOM) and observe the running daemon's next order switch, no restart, isolated NAV — proven *before* seeding new strategies.

### Phase 2 — Standing Offline Fail-Fast Gate
- **Purpose:** kill bad challengers in minutes, before any live wall-clock is spent.
- **Components:** promote `eval_crypto_dist_v1`'s leakage-safe purge-embargoed fold pattern (`scripts/eval_crypto_dist_v1.py`, `domains/crypto/backtest.py`) into a **standing** `gate_challenger` CLI. Per-domain **naive baseline** (crypto: climatological bracket base-rate; CSP: fixed-delta short put; TSMOM: 1/N momentum) and a **realistic fee/slippage model** (else the gate rubber-stamps HFT garbage). Decision-relevant metric (RPS/CRPS/PSR-from-OOS-returns), minimum effect size + minimum windows. LOB-replay (`backtesting/lob_replay.py`, `execution/lob_replay.py`) wired **only** for execution-sensitive arms (order-flow/S5b), not monthly CSP or daily TSMOM.
- **Interface:** `PASS/FAIL` + report; a `FAIL` blocks promotion and increments the global `n_trials` counter (Phase 5).
- **Exit criteria:** re-derive the historical `dist_v1` FAIL through the standing gate (regression anchor); a deliberately-broken challenger fails; a known-good one passes.
- **Note:** the gate is for **variants and model updates**, not the initial seed of authored-but-never-backtested strategies (those go to shadow at micro size — Phase 4).

### Phase 3 — Crypto Bayesian Un-Orphaning (highest-value Bayesian win)
- **Purpose:** stop discarding the crypto posterior; make Bayesian online updating the fast-domain adaptivity layer.
- **Components:** (a) route the computed posterior into a **blend** with the LightGBM prob (cross-validated stacking weights on a rolling holdout, no peeking) replacing the discard at `domains/crypto/model.py:1107`; (b) `CryptoBayesianUpdateSubscriber` cloned from `domains/weather/bayesian_update_subscriber.py`, registered in `factory.py:154` — **Dirichlet-multinomial** conjugate update on each bracket settlement (exact, no MCMC); (c) a **calibration (ECE) gate** on posterior vs empirical bracket frequency. Do NOT revive the disabled DirichletStacker; do NOT timer-retrain Stan (online conjugate handles drift; retraining shallow data injects noise).
- **Interface:** the blend is a new challenger `crypto_bayes_blend_v1` scored by the Phase-2 gate, then shadow-traded (Phase 1).
- **Exit criteria:** the posterior is persisted + consumed (not discarded); the gate shows RPS/ECE vs baseline; the online update visibly sharpens the posterior across settlements.

### Phase 4 — Seed the Dormant Strategies
- **Purpose:** put the ~15 already-built strategies into measured experimentation now.
- **Components:** a **generic seeder** (mirror `run_r_strategies.py`) that, per strategy: reads a pre-registration manifest entry (Phase 5), gives each its own checkpoint (parametrize `write_ocaml_paper_returns.py --checkpoint`), lifts the ADR-002 gate via `SIBYL_ADR002_OVERRIDE=shadow-soak` for the dormant OCaml arms (dispersion/gamma_scalp/butterfly/collar/ratio/protective_put/…), routes each to a `@shadow` sleeve at **micro fixed size** (1 risk unit), and taps its `returns.jsonl` → tournament + scoreboard. Wire `VRPHarvestStrategy` (`trading/vrp_harvest.py`) to the same rails (it has a paper service but feeds no measurement). Un-dark the multi-horizon TSMOM (`futures/mop_signal.py`) as a challenger vs vanilla single-horizon.
- **Interface:** one seeder + one instance-templated runner, NOT 15 one-off systemd units.
- **Exit criteria:** ≥12 dormant strategies each produce an isolated PnL series; each has a manifest row; each is 1/N-weighted (no allocator yet).

### Phase 5 — The Honesty Layer (cross-cutting; lands alongside 0–4)
- **Purpose:** make every claim falsifiable and immune to forking-paths overfit.
- **Components:**
  - **Pre-registration manifest** (`configs/strategy_manifest.toml` or PG table): thesis, benchmark, cost model, min-sample, kill-criteria — recorded *before* first trade.
  - **Global monotonic `n_trials` counter** (PG): incremented by every seed/variant/gate-run, including discarded; consumed by DSR so the deflation is real, not theater.
  - **Per-strategy benchmark + transaction costs** so PSR/DSR measure *alpha*, not "positive Sharpe" (CSP vs put-write index; TSMOM vs 1/N momentum; vol-arb vs delta-hedged underlying). Thread the venue `CostModel` (per [[project_crypto_zero_fee_accounting_2026-06-23]] — no zero-fee accounting).
  - **Options fill simulator** driven by the OCaml pricing stack — Alpaca paper option fills are fiction; without this we measure Alpaca's fill model, not edge. This gives the dormant Heston/SABR math a real job.
  - **1/N equal-risk control portfolio** — the flywheel's value = its **excess over 1/N**. If the learner can't beat equal-weight, "it learns" is falsified. This is the top-level success metric.
  - **Paired improvement test** (replaces OLS slope): Diebold-Mariano / block-bootstrap on per-period score *differences* (challenger vs incumbent, same window) + SPRT/CUSUM/Bayesian change-point with a ROPE. Surface next to `/api/portal/rolling-ic`.
  - **PBO batch-rejection** (batch PBO>0.5 → reject whole batch), **FDR (BH q=0.10)** across the seeds, hard **min-sample floors** (30 crypto / 8 CSP / 30 futures), **kill criteria + active demotion**.
- **Exit criteria:** DSR reads the global counter; the 1/N control curve is live; the paired test replaces any slope view; a decayed strategy auto-demotes.

### Side-quest (parallel, Day 0–1) — Funding-Harvest → Scoreboard
- **Purpose:** attach a series to the system's fastest clock (8h), currently dark.
- **Components:** a funding-P&L ledger (Kraken spot + Bybit perp fills) → `persist_strategy_series_point(domain, metric_kind="psr"/"expectancy")` every 8h. Mirror `csp_executor/measurement.py`.
- **Exit criteria:** ~30 points ≈ 10 days to a first funding PSR.

### Phase 6 (DEFERRED, ~6mo) — Hierarchical Bayesian Allocator
- Replace 1/N with a Stan **partial-pooling / James-Stein shrinkage** model (`alpha_i ~ Normal(alpha_mu, tau)`), run via `r_bridge`/cmdstanr, allocating by shrunken posterior `P(alpha_i > cost)`. This is the honest "Bayesian strategy selection" — NOT Thompson sampling (non-stationary/heavy-tailed/correlated PnL → Thompson chases spurious winners). Add r_bridge EVT/GARCH/copula as **hard sizing/cluster-cap gates** (dynamic vol-target for TSMOM). Gate on ≥50 obs/arm.

### Phase 7 (DEFERRED) — Bounded STRATEGY_VARIANT Generator
- A `STRATEGY_VARIANT` ticket kind + materializer emitting **constrained param-specs over existing templates** (TSMOM lookback/vol-target; CSP delta-band/IV-rank). Hard trial budget per template per quarter; holdout variants never see; PBO batch-gate; global n_trials. Only after the leaderboard is trustworthy.

### Phase 8 (DEFERRED) — Options-Research Signals into Equities
- The ~14 cross-sectional *signals* in `research/categories/options.json` (put-call-parity deviation, IV-smirk, variance-risk-premium predictor, risk-neutral moments…) drop into `equities/feature_catalog.py` as challenger features. Data via Public.com chains (`mcp__public__get_options_chain`) + AlphaVantage historical options. Slow-domain, so lower priority for this push. The remaining ~22 options items are new-strategy or pure-pricing research (defer).

## 6. Cross-Cutting Concerns

- **Error handling:** measurement/subscribers are **fail-soft off the hot path** (never break the order loop); gates are **fail-closed** (uncertain → HOLD). Reuse the ADR-005/021 fail-closed idioms.
- **Testing:** unit tests mirror source (`tests/unit/...`); each phase ships a regression anchor (Phase 2's `dist_v1`-FAIL replay; Phase 0's cent-level reconciliation). Verify with the full CI mirror `just pre-push`, per [[feedback_full_ci_verify_not_subset]].
- **Deploy:** gmk surgical deploy; persistent daemons import `sibyl` once → must restart on code change (per [[feedback_gmk_surgical_deploy_and_live_state]] / restart_stale_daemons).
- **Data acquisition:** options chains + greeks (Public.com $0, AlphaVantage historical); funding rates (Kraken/Bybit); LOB (Kraken capture already accruing). Acquire keys as needed.

## 7. What We Explicitly Do NOT Do (and why)

- **Thompson-sampling allocator now** — amplifies overfit on non-stationary/heavy-tailed/correlated PnL. (→ 1/N+DSR now, hierarchical Stan later.)
- **OLS-slope improvement view** — flags autocorrelated noise as improvement. (→ paired DM/bootstrap.)
- **Alpaca sub-accounts / 15 systemd units / restart-on-promotion** — operational theater / orphans orders. (→ sleeve-NAV + per-tick resolution.)
- **Revive DirichletStacker; timer-retrain Stan** — over-parameterized / injects noise on shallow data.
- **Autonomous variant generator concurrent with seeding** — drowns the leaderboard in variance before it's trustworthy.

## 8. Sequencing & Success

**Critical path:** Phase 0 (sleeves) → Phase 1 (transmission) → Phase 2 (gate) → Phase 3 (crypto Bayesian) → Phase 4 (seed). Phase 5 honesty rails land alongside; funding side-quest parallel.

**~10-day first signals:** offline fail-fast (Day 5–6, instant), funding PnL (Day ~10), first isolated options PnL (Day 3–4), first crypto shadow A/B settlement (Day ~10).

**Definition of "it's working" (falsifiable):** the shadow portfolio, allocated by the flywheel's rules, shows a **statistically-significant excess over the 1/N control** on a paired test, across a pre-registered window, with DSR surviving the global `n_trials` penalty — for at least one fast domain. Anything less is not yet a learning flywheel.

## 9. Open Questions for Review

1. Sleeve attribution: tag via `client_order_id` prefix vs a side table mapping `leg_group_id → strategy_id`? (Leaning `client_order_id` — survives restarts, no join.)
2. Manifest home: `configs/strategy_manifest.toml` (git-reviewable) vs PG table (queryable, matches registry)? (Leaning TOML for reviewability + a PG mirror.)
3. Should this graduate to **ADR-023** on approval, given it reshapes the flywheel contract? (Recommend yes.)
