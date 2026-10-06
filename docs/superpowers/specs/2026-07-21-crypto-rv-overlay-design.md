# Crypto RV Overlay + v18 density — design

**Date:** 2026-07-21
**Status:** Design — approved (operator "looks good get started" 2026-07-21)
**Related:** [[project_crypto_v18_decision_2026-07-21]]; `docs/superpowers/specs/2026-07-18-crypto-distributional-forecaster-design.md` (Phase-0 gate); ADR-002 §1 (retail live guard), ADR-004 (multi-domain live), ADR-005 (operator gate).

## Reconstruction — where the live crypto routing path stands (investigated 2026-07-21)

- **`configs/live_crypto.toml` exists and is fully specced** — `mode="live"`, `paper_mode=false`, real $100 bankroll, tight risk (10% daily-loss kill, 5% max/contract), `[strategy.directional]` with `min_edge_cents=10`, dynamic order-book cost model, Kelly caps, `model_dir=models/crypto_v16b`. Commit trail: "Wire 7 disconnected crypto alpha components", "Pre-launch final fixes".
- **BLOCKED, never deployed.** `LiveTrader._enforce_production_venue_policy()` (execution/live_trader.py:897, `_PRODUCTION_FORBIDDEN_VENUES={kalshi,polymarket,deribit}` :491) raises `RuntimeError` for a live-mode Kalshi client (ADR-002 §1). ADR-004 nominally supersedes it but the **code guard was never lifted**. No live-crypto systemd unit.
- The Signal→6-layer-RiskManager→TradeExecutor→order plumbing is venue-agnostic and complete; the only live gaps are (a) lift the Kalshi guard (real-money ADR call — operator), (b) pass a real `KalshiClient` + deploy.

## The reframe (from the exploration)

1. **Production crypto already derives coherent bracket probs from a vol-scaled LOGNORMAL density.** `CryptoPredictionModel._coherent_partition_for_event` (model.py:1036) calls `lognormal_p_above(spot,vol,tte)` (event_ladder.py:201) → `band_probabilities(markets, p_above)` (event_ladder.py:104). The strike-blind v17 DL cohort is ONLY in the shadow/tournament stream — it never touched serve. So **"v18" = a one-seam density swap** (`lognormal_p_above` → a vol-scaled Student-t `p_above`).
2. **The "RV overlay" largely already exists.** `DirectionalStrategy` (trading/directional.py:540) computes `edge = calibrated_model_prob − market_price` net of `KalshiCostModel` fees (touchable-quote aware, directional.py:59-76 / :884-903), Kelly-sizes it, and the scalar-bracket partition is handled by `BracketExposure` (kalshi/dedup.py:298) + `position_limits._check_bracket_concentration` (Layer 4c, position_limits.py:775 — joint exposure, per-event leg-count + $ caps). Taker-first→maker maps to `DirectionalStrategy`→`MarketMaker`/`AvellanedaStoikov` (both exist).
3. **Retiring v17 is clean.** Shadow-only user daemon `sibyl-paper-crypto-v17-cohort.service`; nothing on the order path consumes it (stacker Brier gate is fail-safe-off; dashboard cosmetic; ADR-005 `count_dl_experts` is tag-keyed so untag/remove the 5 registry entries, don't just deprecate).

## Design — phased, de-risk-gated (mirrors the Phase-0 discipline)

### Phase A — v18 vs the existing lognormal (cheap, decisive, FIRST)
Empirically compare the vol-scaled **Student-t** density vs the production **lognormal** (Gaussian-tailed) on tail-stratified calibration + bracket Brier, on real KXBTCD daily data (h=24, the traded horizon; moneyness ladder 0.77→1.15). Fit each by MLE on a purged train split; score reliability (predicted p_above vs empirical exceedance) + tail-CRPS on the holdout. **Signal so far:** fitted Student-t ν≈2.8–3.4 on real BTC/ETH (extremely heavy vs lognormal ν=∞), so the lognormal likely mis-prices the mid/tail ladder.
**GATE:** if Student-t is materially better-calibrated at the traded ladder → build v18 (the density swap). If not → the lognormal is already the calibrated density; skip v18, use it for the overlay. Reuses `studentt.py`/`calibration.py`/`returns_target.py` (already on main).

**PHASE-A RESULT (2026-07-21, gmk, h=24, real KXBTCD ladder, n_holdout≈5985/asset) → GO, build v18.** Student-t materially beats the lognormal on tail-stratified calibration: BTC mean-abs-calib-err 0.013 vs 0.019 (**−35%**), ETH 0.016 vs 0.033 (**−50%**); tail-CRPS −3.0%/−3.8%. The gain is concentrated at the near-money/shoulder brackets (0.98–1.05) where the ladder trades and outcomes aren't deterministic — the thin-tailed Gaussian over-prices the near-tail ~2–3× (e.g. BTC 1.02: emp 0.137, Student-t 0.166, lognormal 0.211). Fitted ν≈2.7–3.2 (extremely heavy) vs lognormal ν=∞ is the mechanism. → **Phase B builds v18 as the density swap.**

### Phase B — RV overlay = harden the directional-on-brackets TAKER path
Not a from-scratch build. Verify + harden: the density → bracket-prob (`band_probabilities`) → fee-aware edge → **joint** bracket-Kelly (`BracketExposure`, not per-leg i.i.d.) chain for scalar brackets; conservative taker thresholds (wide `min_edge_cents`, small size); the partition/leg-count/$ caps bind. Retire v17 in parallel (disable unit + untag registry). Panel-consult the overlay's adverse-selection handling before finalizing (v18 has no directional edge → exposed to informed flow).

### Phase C — shadow-proof (the panel's guardrail)
Run the crypto **paper** book on the live KXBTCD ladder with the chosen density; measure calibration + hypothetical P&L **net of fees + adverse selection** over a soak. The live gate is on the **strategy's expectancy**, NOT the forecaster's Brier. Then the operator decides the venue-guard lift + live deploy (real money, ADR-005 sign-off).

## Guardrails (panel-mandated, [[project_crypto_v18_decision_2026-07-21]])
- v18 is a CALIBRATED DENSITY, not an edge — gate live capital on the RV overlay P&L, not the forecaster.
- Continuous PIT calibration circuit-breaker (auto-halt routing on live-settled calibration decay).
- No live capital until the overlay beats fees+adverse-selection+slippage in shadow at statistical power + operator sign-off.

## Non-goals (MVP)
- No maker/quoting layer yet (taker-first; maker is the documented evolution).
- No lifting the live venue guard in this effort (operator/ADR decision, gated on Phase C).
- No new neural forecaster (candidate_4 shelved; density is analytic).

## Phase C — taker rules + shadow-proof soak (panel-designed 2026-07-22, 5 legs)

**Framing (all legs):** v18 is a CALIBRATION model with zero conditional edge, so any apparent taker edge is either (RV) an uninformed LP mispricing the density — tradeable — or (AS) the market pricing information v18 lacks — a pickoff. The taker cannot filter for signal quality; it can only filter for **contexts where the counterparty is plausibly uninformed**. The live-snapshot "+17.5¢ edge on a 37/41 near-money hourly bracket" is the canonical AS pickoff → do not take.

### MVP taker rule set (apply in order; ALL must pass)
1. **Confidence-asymmetry (THE critical gate):** trade only where v18 is MORE confident/extreme than the market in the trade direction — BUY iff `v18_prob > market_prob AND v18_prob > 0.5`; SELL(NO) iff `v18_prob < market_prob AND v18_prob < 0.5`. SKIP if v18 is *less* extreme than the market (market knows something v18 doesn't = toxic direction).
2. **Spread band:** trade only `spread ∈ [2,8]¢`. Tighter → informed LP (pickoff); wider → LP defending against something.
3. **Staleness:** quote age < 1.5s (hourly) / < 60s (daily); skip if spot moved since the vol/model snapshot.
4. **AS-state halt:** halt the symbol if VPIN/PIN z > 1.5 (or an intraday spot jump); resume when z<0.5 for 60s.
5. **Edge threshold with rent cushion:** `net_edge ≥ max(6¢, 1.5×spread)` after Kalshi fees (0.07·P·(1−P)/side).
6. **Interior `between` brackets ONLY for the MVP** — tails are where information events live; v18's calibration advantage is in the interior where vol-scaling dominates. Tails reopen only after the interior soak passes.
7. **Size:** `min(bounded-Kelly, 0.25×visible_depth, $25/leg)`, ONE exposure unit per event (BracketExposure), ≤$100/event. No leg pyramiding.
8. **Realized-AS cooldown:** 3 consecutive edge-opposite settlements on a symbol → halt it 1h.

### Shadow-proof soak (the panel guardrail: gate on STRATEGY P&L, not calibration)
- **Fills:** conservative assume-fill-at-quote + anti-pickoff guard (if the quote is cancelled/crossed within 500ms, mark picked-off and fill at the moved price) AND size ≤ displayed depth (or `fill_probability ≥ 0.90`). Not naive fill-at-quote.
- **Settlement:** hold to expiry; `leg_pnl = side·(outcome − entry) − fees`; `event_pnl = Σ legs` (one exposure unit/event = the independent observation; NO leg-level tests — legs are negatively correlated by construction).
- **Baselines (paired):** (1) v18-overlay vs no-trade (beats fees+AS at all?) + (2) v18-overlay vs **lognormal-overlay** same gates (does the calibration edge CONVERT to P&L?). Optional (3) naive-taker (no gates) to prove the filters matter.
- **Power/N:** the paired-vs-lognormal test is the powered one (σ_diff ≈ $15 → **~440 events**, ~14 days across KXBTC/KXETH hourly + KXBTCD daily ≈ 50 events/day); the unpaired-vs-no-trade needs ~4900, so lean on the paired test. (DeepSeek/Kimi argue 1000 for a lower-edge one-sample; 440–1000 is the range.)
- **STOP (early kill, n≈100):** AS-rate (fills settling opposite edge sign) > 60% OR mean event P&L < −$3 → shelve. Also paper-drawdown sanity cap.
- **GO (n≈440–1000):** v18-overlay mean event P&L 95%-CI-lower > 0 (beats no-trade) AND paired v18−lognormal 95%-CI-lower > 0 (calibration converts) AND AS-rate ≤ 55% AND picked-off-fill rate ≤ 15%. → promote to **live paper** ($5/event, 200 more events) → then operator sign-off for real capital.
- **Interpretation if GO not met:** (1)-fails-but-(2)-holds → v18 better-calibrated than lognormal but neither beats fees+AS → taker structurally unprofitable, revisit as maker-only. (2)-fails-but-(1)-holds → the gates capture generic rent not v18-specific edge → revisit gates R1/R4/R6.

### Phase-C progress (2026-07-22)
- Real v18 params fit on gmk (BTC c=0.810/ν=3.38, ETH c=0.784/ν=2.83, n=19947); artifact validated (round-trips into `V18Density`).
- Live-ladder chain validated end-to-end (live Kalshi KXBTC → parse → `CryptoPredictionModel.predict_full` → bracket probs → fee-net edges). The density difference is confirmed real + horizon-dependent (daily K=+2%: v18 0.244 vs lognormal 0.259; hourly far tail: v18 13× more mass). NOTE: the snapshot's live contracts routed through a non-density model path (`band_prob_method=None`) — a soak must ensure the coherent-ladder (live-spot) density path is exercised.
- NEXT (build): the taker overlay (rules above) + the soak harness (sampler/logger/settlement/paired-stats, ~300 LOC) → run the ~14-day soak. THEN (after #1422 panel-review+merge): register v18 + retire v17.

### Phase-C build complete (SDD, 2026-07-22)

Built `src/sibyl/trading/crypto_rv_overlay/` (8 modules: `rules` / `as_state` / `fills` / `settlement` / `market_context` / `ledger` / `sampler` / `paired_stats`) + `scripts/run_crypto_rv_soak.py` + `deploy/systemd-user/sibyl-crypto-rv-soak.service`, via subagent-driven-development (10 tasks, fresh implementer + independent reviewer per task, every task ground-truthed by the controller). Implements the panel-designed 8-rule taker chain, evaluating every live KXBTC/KXETH/KXBTCD bracket under BOTH the v18 and lognormal densities each cycle, tracking positions to settlement against Kalshi's own posted `result`, and logging the fully-resolved decision to `data/research/crypto_rv_soak_events.jsonl` — a **settlement-first ledger** design (traded rows written exactly once, at settlement; skip rows written immediately at decision time — an append-only ledger can't back-fill an outcome onto an earlier row; a plan self-review caught this before any task was dispatched). AS-state halt (rule 4) uses a rolling jump-z-score of realized returns, not a VPIN/PIN z-score — nothing in the codebase computes the latter (verified during planning) and the spec explicitly offers "an intraday spot jump" as an alternative signal.

**Verification:** full subsystem 102/102 unit tests pass; crypto-domain regression 2246/0 (this branch adds no crypto-domain change beyond the already-merged v18 density); ruff + mypy clean across all 10 source files. Task reviews (Opus for the two integration-heavy tasks, sampler + daemon) confirmed the two safety-critical invariants directly: **zero order-placement calls anywhere in the daemon** (paper-only; only `get_events`/`get_markets`/`close` are used) and the **exactly-once settlement-first ledger** (traded→stored-not-logged, settled→logged-once, unresolved→left-open-never-guessed). The critical dual-density independence property was reviewer-verified as genuine and structural (lognormal = `density_source_for(v18=None)`, v18 = `density_source_for(v18=dict)`; fresh `p_above` closure per call, no shared cache — reviewer independently reproduced the divergence-test numbers).

**Fixes applied during review:** (1) `realized_vol_annualized` returned `NaN` (not `None`) on a bad tick — a zero/negative close makes `nan <= 0` False, so a NaN vol would slip past downstream `vol <= 0` guards; fixed with an `isfinite` + positivity guard before the log. (2) **Critical clock-domain bug in the daemon** — settlement recorded the rule-8 cooldown with wall-clock `now.timestamp()` (~1.75e9) while `evaluate_bracket` checks it with monotonic `loop.time()` (~1e5), so `in_cooldown` would read True forever and freeze an asset out of trading for the whole soak; fixed by threading one monotonic stamp per cycle into both the settle and evaluate halves, with a regression test verified to fail-old / pass-new.

**KNOWN LIMITATIONS — must be closed BEFORE starting the real 14-day soak (do not deploy-and-forget):**
- **Open-position state is in-process only.** `SamplerState._open_legs` is not persisted; a daemon restart (the unit is `Restart=on-failure`) drops all in-flight *traded-but-unsettled* legs, so their settlement rows are never written while skip rows are already durable on disk — an asymmetric bias that silently loses trades from the paired PnL comparison. Needs a JSON-sidecar persist-on-change + rehydrate-on-startup before the soak can survive a restart without corrupting its own evidence.
- **The anti-pickoff guard is inert as wired.** `propose_fill`/`confirm_fill` run back-to-back in one cycle against the *same* quote, so `picked_off` is structurally always False and `picked_off_rate` is always 0 (the GO gate's `picked_off_rate ≤ 0.15` is therefore trivially satisfied). The soak's core question is still answered — **AS-rate** (a fill settling opposite its edge, measured at settlement) is the real adverse-selection signal and is fully live — but the sub-second-pickoff sub-metric is not. Genuine cross-cycle pickoff detection needs a `PendingFill` carried on `SamplerState` from cycle N and confirmed against cycle N+1's fresh quote.
- **The measuring phase begins at #2473 PR-1's deploy; everything before it is a no-book phase (recorded 2026-10-03).** The daemon has run on gmk since 2026-07-23 (first ledger row 2026-07-23T14:45:52Z), but it could not see a book. origin/main's `parse_orderbook` read every live Kalshi book as EMPTY, because the venue removed the integer book shape on 2026-03-12 (#2473). So every near-miss that reached the touch logged `empty_touch_depth`, and **0 of 13,291,954 rows traded**: 2026-07-23T14:45:52Z to 2026-10-03T12:22:10Z, over the live ledger plus 53 rotation segments in `data/research/archive/crypto_rv_soak_events/`, read on gmk at 2026-10-03T12:34Z. The soak did not measure what it was registered to measure.
  - The ~14-day clock and the STOP (n≈100) / GO (n≈440–1000) count start at #2473 PR-1's deploy. The exact instant is stamped in the PANEL-VERDICT / deploy comment on the #2473 PR-1 pull request, which is the reference for it.
  - Nothing has to be excluded for the verdict: `paired_stats.compute_paired_comparison` reads only traded, settled rows, and the pre-deploy phase has none. Skip-reason diagnostics (`skip_reason` counts) span both phases and must be split at the stamped instant.
  - Both arms read one memoized touch snapshot per ticker per cycle (`_touch_snapshot`), so the fix reaches v18 and lognormal equally; the comparison stays paired.
  - The touch rule changes at the same deploy. The depth re-evaluation (Phase B, propose) prices AND sizes from the book's touch alone, so the decision is re-made at the venue's price, and a one-sided touch is skipped as `one_sided_touch`. Phase A (confirm, next cycle) re-quotes from the SAME memoized book touch, so a proposal and its confirmation read one price source; `picked_off_rate` is a GO-gate metric. An unavailable, unreadable or one-sided book there skips as `pending_touch_unavailable` / `pending_touch_schema_invalid` / `pending_one_sided_touch`. The old comparison against the listing's quote, and its `touch_price_moved` skip, are gone: the listing's prices keep a legacy conversion until weather v3 look-1, which let a 1¢ adverse move pass. Book levels round conservatively: a YES bid down, a YES ask up.
  - Monitor `python scripts/run_crypto_rv_soak.py --score` against the STOP / GO thresholds from that instant.
