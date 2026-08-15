# Session handoff — 2026-07-21 to 07-22 — Crypto v18 density + RV overlay (Phases A/B/C)

**Supersedes** `mem:handoff/_archive/session_handoff_2026-07-17_18_v17-candidate4-spec` (that memory only covers the spec-approval stage; everything below happened after it).

## Arc summary

v17 (5-model strike-blind DL cohort, shadow-only) was root-caused as never having touched the serve path, and its proposed successor `candidate_4` (a neural distributional forecaster) was rigorously de-risked via a Phase-0 gate (`docs/superpowers/plans/2026-07-18-crypto-distributional-phase0.md`, PR #1412 merged) and **shelved** — a block-bootstrap significance test found NO conditional headroom beyond volatility anywhere on the horizon×moneyness surface (an initial daily "GO" was noise once properly significance-tested).

That STOP redirected the effort: instead of a new neural forecaster, empirically compare the existing production **lognormal** bracket density against a **vol-scaled Student-t** — cheaper, decisive, reuses `models/distributional/` primitives already on main. Panel unanimously approved (`mem:project_crypto_v18_decision_2026-07-21` in mac auto-memory) shipping this as **v18** + retiring the v17 shadow cohort, once the user revealed a previously-unremembered in-progress live-crypto-routing effort raised the stakes enough to justify the build. Design doc: `docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md`.

## Phase A — RESULT: GO (2026-07-21, live on gmk)

Student-t (fit by MLE, purged split) materially beats lognormal on tail-stratified calibration on the real KXBTCD daily ladder (h=24, n_holdout≈5985/asset): BTC mean-abs-calib-err −35%, ETH −50%, concentrated at the traded 0.98–1.05 shoulder brackets where lognormal over-prices ~2-3×. Fitted ν≈2.7–3.4 (extremely heavy) vs lognormal's implicit ν=∞.

## Phase B — BUILT, PR #1422 OPEN (not yet merged)

Flag-gated, fail-safe density swap. Branch `claude/crypto-v18-build-2026-07-21`, latest commit `ab9df588`.

- `src/sibyl/domains/crypto/density_v18.py` (NEW) — `studentt_p_above` closure, `V18Density` frozen dataclass, `load_v18_density(model_dir)`, `density_source_for(asset,...,v18)` selector (returns exactly `lognormal_p_above` when v18 absent/asset unknown).
- `src/sibyl/domains/crypto/model.py` (MODIFIED, production serve path) — `__init__` flag `SIBYL_CRYPTO_V18_DENSITY` (default OFF) + params loaded from `SIBYL_CRYPTO_V18_PARAMS_DIR` (default `models/crypto_v18`, deliberately NOT `self._model_dir`/crypto_v16b — a final-review fix, see below). Two call sites (`_coherent_partition_for_event`, `_predict_between`) route `p_above` through `density_source_for`; provenance stamped (`studentt_ladder`/`studentt_digital_spread` vs `lognormal_ladder`/`bs_digital_spread`).
- `scripts/fit_crypto_v18_density.py` (NEW) — fits {loc,c,nu} per asset → `models/crypto_v18/params.json`.
- `scripts/register_crypto_v18.py` + `scripts/retire_crypto_v17_cohort.py` (NEW) — register v18 shadow_production; strip `dl_expert` tag from v17's 5 registry entries + deactivate tournament challengers (idempotent, dry-run default, fail-soft if tournament state absent).

**Verified independently (not just self-reported):** default construction → `_v18_density is None`; flag-off band prob == lognormal to 1e-6; full crypto suite 2224 passed / 0 failed both before and after review fixes; flag-ON routing test showed real divergence (BTC [63k,65k] @ spot 64k: OFF=0.3593 bs_digital_spread, ON=0.4474 studentt_digital_spread).

**Final-review fix (important):** `load_v18_density(self._model_dir)` would have read from the SERVING model dir (crypto_v16b), never finding v18 params — flag-ON would have silently stayed lognormal forever. Fixed via the dedicated `SIBYL_CRYPTO_V18_PARAMS_DIR` env var. Also fixed asset-casing parity between routing and provenance, and documented the unused `rate` param.

**Built via SDD** (subagent-driven-development): 4 tasks, each ground-truthed directly by the controller, not trusted from agent self-report. Ledger: `.superpowers/sdd/progress.md` on the branch.

**NEXT for PR #1422: still needs a `panel_review` of the diff before merge** (standing rule) — only a whole-branch opus review has run so far, not the multi-provider panel.

## Phase C — IN PROGRESS (not yet built: taker overlay + soak harness)

Panel-designed (5 legs, 2026-07-22) taker rule set + shadow-proof soak spec appended to the design doc's "Phase C" section. Key framing: v18 is a CALIBRATION model with zero conditional edge — any apparent taker edge is either RV (uninformed LP mispricing, tradeable) or AS (informed flow, a pickoff); the taker can only filter for *contexts* plausibly uninformed, not signal quality.

**MVP taker rules (all must pass):** confidence-asymmetry gate (only trade where v18 is MORE extreme than market in the trade direction — the critical filter), spread∈[2,8]¢, staleness<1.5s/60s, VPIN/PIN halt, net edge≥max(6¢,1.5×spread), interior `between` brackets only (tails deferred), Kelly-capped tiny size (≤$25/leg, one BracketExposure unit/event, ≤$100/event), 3-consecutive-adverse-settlement cooldown.

**Soak spec:** paired v18-overlay vs lognormal-overlay (the powered test, σ_diff≈$15 → ~440 events/~14 days across KXBTC/KXETH hourly + KXBTCD daily); conservative assume-fill-at-quote + 500ms pickoff guard; STOP early at n≈100 if AS-rate>60% or mean P&L<−$3; GO at n≈440-1000 if both 95%-CI-lowers>0 AND AS-rate≤55%.

**Done so far:** real v18 params fit on gmk (BTC c=0.810/ν=3.38, ETH c=0.784/ν=2.83, n=19947); live-Kalshi ladder chain validated end-to-end (real KXBTC quotes → parse → predict_full → bracket probs → fee-net edges); confirmed the density difference is real and horizon-dependent; demonstrated a concrete AS pickoff example (+17.5¢ apparent edge on a 37/41 near-money hourly bracket that the rules above would correctly reject).

**Gotcha found + noted, not yet fixed:** the live snapshot's contracts routed through a non-density model path (`band_prob_method=None`) — before running the real soak, confirm the coherent-ladder (live-spot) density path is actually the one being exercised, or the soak will silently score the wrong code path.

**NOT YET BUILT:** the taker overlay implementing the rules above, and the soak harness (sampler/logger/settlement/paired-stats, ~300 LOC estimate). The 14-day soak has not started.

## Open items / next steps (in order)

1. `panel_review` PR #1422's diff (standing rule, not yet done for this PR specifically).
2. Merge PR #1422.
3. Build the Phase-C taker overlay + soak harness.
4. Run the ~14-day soak; evaluate GO/STOP at n≈100 (early kill) and n≈440-1000 (full decision).
5. Register v18 (shadow_production) + retire v17 cohort — mechanically ready (scripts built + verified in #1422) but deliberately deferred until after the soak per the plan's GATE section (retiring v17 is inert/safe regardless of soak outcome, so could be done earlier as pure housekeeping if desired).

## Guardrails (panel-mandated, do not relax without re-consulting)

- v18 is a calibrated DENSITY, not an edge — live capital gates on the RV-overlay's realized P&L, not the forecaster's calibration metric.
- A continuous PIT calibration circuit-breaker (auto-halt routing on live-settled calibration decay) is required before any live-capital promotion — not yet built.
- No live capital until the overlay beats fees+AS+slippage in shadow at statistical power AND operator sign-off.
