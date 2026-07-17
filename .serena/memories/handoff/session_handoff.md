# Session handoff — 2026-07-17 (mac, domain workstreams while the arcs soak + /sync)

All paper, no live-capital change. This session ran the interstitial work while the
major arcs soak (ADR-025 MLB look-1 accruing, Aug-19 prereg frozen, crypto v17
post-fix). A 7-agent per-domain audit + full panel consult produced a ranked plan;
executed top-down, every item panel-reviewed + gmk-deployed + live-verified.

## Shipped this session (all merged + deployed)
- **#1379 weather settler city-code + series refresh** — `normalize_city` in the
  settler (NY had 678 legs/0 settled ever = the fleet's only measurement FAIL) +
  `_WEATHER_SERIES` to the 5 live mapped cities. NY 0→328 settled in 90s.
- **#1380 economics KXGDP settler + release-date parser + live contract list**;
  **#1381 E3 Phase A** — settler carries realized scalars for the ladder-CRPS scorer.
  Deadline: FOMC Jul-29 + Q2 GDP Jul-30 settle the 3,983-recorded/0-settled chain.
- **#1382 NFL prep** — tournament bar 0.62→0.636 (ADR-024 honest) + Sat injuries
  refresh unit; gmk ops: deployed the never-deployed #1253 retrain timer + fixed the
  dead-idling cohort daemon config (3 real predictors).
- **#1383 basis tick 86→588** — un-dead the IBKR futures quote path (Error 300 since
  Jul-13; 86 was never legal for FUT).
- **#1384 E4 quarantine + sleeve kills** (operator-approved, panel 6/7) — 3,226
  strike-less economics orphans quarantined `unresolvable_instrument:`; measurement_health
  now excludes quarantined rows (defuses the mid-Aug stale_open trip). Killed
  sibyl-strat@{butterfly,gamma_scalp} per ADR-023 §3-D4; `docs/preregistration/2026-08-19-campaign-log.md`
  records both + the mark-noise structural observation (all strat@ arms 4-12x levered).
- **#1390 weather IEM archive fallback** — settled the ~296 aged NY legs
  (api.weather.gov ~1wk retention); **measurement-health FAIL→warn (last FAIL cleared)**,
  settled events 24→36 → **W-c ≥25 trigger FIRED**.
- **#1392 weather W-c PAVA coherence** — Option A model-side memoized coherent ladder
  (panel 6/6 + 2 impl rounds); `ladder_cache.py` + `_coherent_ladder_probability`
  finally call the tested PAVA. Live proof: NY/CHI exceedance ladders strictly monotone.

## Open / soaking (untouched, waiting)
- ADR-025 MLB look-1: accruing toward n=100 (daily `sibyl-adr025-mlb-look1.timer`,
  verdict ~late-Jul-Aug); NHL forward-gate wired (#1389, parallel session), data-bound
  until Oct-7.
- Aug-19 prereg §§1-8 FROZEN (options sleeves booking/manifest/cost/control_1n + crypto
  paired ledger). Weather CRPS is observe-only, NOT frozen.
- Economics E3 Phase B (Fed-partition RPS + ladder-CRPS scoreboard routes) — the
  follow-up to #1381's scalars. Crypto v17 calibrator refit — accrual-gated post-fix.
- Weather residual: weather_v2 stale_open (~300 June legs beyond IEM reach) may need the
  same quarantine-class disposition if they never drain.

## STRAND flagged (operator decision — NOT resolved by /sync)
A coherent **v1.1 release / promotion-evidence feature** was built directly in the
git-read-only primary checkout by a parallel session and never PR'd: `tournament.py`
refactor (`effective_*` locals + `promotion_evidence()`), `scripts/seed_equities_challenger.py`,
untracked `scripts/verify_v1_1_release.py` + `tests/unit/research/test_v1_1_promotion_evidence.py`
+ `tests/unit/scripts/test_verify_v1_1_release.py` + `docs/releases/`, and CHANGELOG/ROADMAP/
TODOS/KEY_CLASSES doc edits. Partially landed via #1388 (ADR-026 v1.1 readiness bar);
the rest is SAFELY STASHED on the primary (`stash@{0}` "sync-2026-07-17-strand-rescue").
Needs a rescue-to-branch-PR vs drop decision. See [[feedback_serena_memories_stranded_in_primary]].

## Lessons this session
- fix one link → re-verify LIVE → expect another (weather settler → back-settle → IEM aged-leg gap → then W-c coherence, a 4-link chain all live-verified).
- pre-decided fix shapes can be RIGHT in intent yet wrong in mechanism once grounded (W-c "crypto-#1352 memoized ladder" was right, but weather has no scan cache → had to BUILD the sibling-threshold plumbing crypto got free).
- panel = prior, source = proof (refuted xgb-bleed + concurrent-collision against source/deployment; accepted stale-memo + event-tear and fixed with the panel's own remedies).
