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
