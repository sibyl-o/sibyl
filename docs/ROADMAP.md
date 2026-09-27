# Sibyl Roadmap

> Forward-looking plan for v1.x → v2.0 → v3.0. Living document — update the
> horizons as work lands. Design rationale: `docs/superpowers/specs/2026-06-15-v1-roadmap-design.md`.
> Release mechanics: `docs/RELEASE.md`. Gate docs: `docs/adr/006-v1.0-ga-readiness.md`
> (v1.0, met) and `docs/adr/019-v2-ga-readiness.md` (v2, forthcoming).
>
> **Status (2026-08-16):** in-tree `1.0.1-dev`; only `v1.0.0` tagged. The week's
> full narrative: `WORKLOG.md` (2026-08-10 week) + `docs/SESSION_LOG.md`.
>
> **RSI (A5-5.2 → block 1), the active research pipeline:** run-3's fresh
> 200-replicate canary-matched null has been computing since 08-14 17:30
> (~42h at this writing — the completion model underestimated K=8 per-replicate
> cost and the weekend's CI traffic taxed its cores; shards are ~85%+
> CPU-bound and healthy, hook-protected through six deploys). Frozen sequence
> on completion (`docs/preregistration/2026-08-15-run3-replay-persistence.md`):
> read-only capture → REPLAY (~30-35h, keep CI quiet) → field-exact identity
> check → binding pooled verdict (`scripts/rsi_pool_verdict.py`: decision
> ceiling k=4, mirror ceiling, slope CI, prevalence, A5-5.4 bands) →
> crit-1/crit-3 derivation → canary (640 real-LLM proposals, 3 failable
> criteria, HALT on any) → **block 1 no earlier than the frozen 2026-08-19
> look** — which the calendar now happens to align with (verdict ~08-18/19,
> canary 08-19, block 1 from ~08-20 if everything passes). Failure branches:
> replay divergence voids the replay (fresh persisting run, +~35h); verdict
> FAIL → amendment/redesign; canary HALT → pre-registered stop.
>
> *(Superseded 2026-09-26. v1.1 is re-bound to weather: see §v1.1's Exit and ADR-026
> Amendment 2026-09-26. This 08-16 distance read, and the cut estimates in this block,
> v1.2's included, are kept as history.)*
>
> **v1.1 distance — measurement-bound, not code-bound.** M1 ✓ MET+closed
> (mlb_20260712 look-1, the system's first completed pre-registered verdict).
> M5 SKIP, M6 WARN (mechanical CHANGELOG/tag work at cut time). The two FAILs:
> 🔴 **M2** stays structurally unreachable until the Path-R chain lands —
> dx sizing-producer fix + the #6→#7→#47 ownership chain + an arms-restart
> decision, then a successor campaign re-accrues the 30-row floor (≈1-2 wks
> eng + ≥30 observation days ⇒ **M2 green ~late September at the earliest**;
> the 08-19 look yields **CONTINUATION / C-d**, NOT a termination — corrected
> 2026-08-17: the frozen protocol has no termination branch at all, and the
> successor is authorized by §9 amendment instead, which does not wait on the
> look; see `docs/audits/2026-08-16-aug19-look-packet.md`). 🟡 **M4** (merit auto-promotion validated end-to-end) is
> accrual-bound: MLB is in season and its weekly retrain (headroom-hardened
> #1852) mints ADR-025 §4 candidates — a forward-gate pass at n=100 settled
> events is ~2-3 weeks of slate away ⇒ **M4 plausibly early-mid September**
> (NHL is offseason until October; NFL preseason). Net: **realistic v1.1 cut
> ≈ late September 2026**, dominated by M2's successor-campaign soak.
>
> **v1.2 — no engineering distance left; it is queued behind v1.1's cut.**
> Correcting an earlier read in this block: the v1.2 rung **already SHIPPED
> 2026-06-17** (see its section below) — `evaluate_adr005_preconditions`
> enforces cohort decorrelation (mean pairwise Spearman < 0.95) fail-closed
> across all 3 §5 consumers, and serving/seeding are satisfied. The live v17
> cohort measuring **0.987** is the gate *working*, not v1.2 work outstanding;
> decorrelating that cohort is a **v1.4** alpha prerequisite (reframed
> 2026-07-12 as a signal-viability problem). Because the v1.x minors are an
> ordered dependency ladder, a v1.2 **tag** needs only v1.1 to cut first plus
> the mechanical release steps ⇒ **shortly after v1.1**, i.e. early October
> 2026 if v1.1 cuts late September. Do not re-plan v1.2 mechanism work.
>
> **This week's queue (2026-08-16 →), expanded in `TODOS.md` as RSI-1..3 /
> REL-1..5:** (1) null-run completion → replay launch, CI held quiet [RSI-1];
> (2) 2026-08-19: run the pre-registered decision protocol — the look reads
> CONTINUATION / C-d, persist the full look table, then the #1618 post-look
> ADR [RSI-2]; (3) the canary (640 real-LLM proposals) once
> the verdict clears [RSI-3]; (4) re-run the contention-killed weeklies
> (DL/MLB/NFL retrains — MLB feeds M4 — and the PM letter) [REL-1]; (5) the
> M2 lever: Path-R dx sizing fix + ownership chain — the single biggest v1.1
> accelerant [REL-2]; (6) operator: the +1242c equities_252d reseed decision
> (#1844 diagnosis) [REL-3]; (7) engineering queue: #1842+#1845
> (trader-owns-its-resources pair) then #1834 [REL-4], and #1545 [REL-5].
>
> **Status (2026-08-01):** in-tree `1.0.1-dev`; only `v1.0.0` is tagged. v1.1's
> measurement build-out shipped (ADR-021/ADR-023, #1115/#1118/#1122/#1199–#1226,
> Aug-19 protocol locked #1240 + amended #1583/#1597/#1601). 🔴 **M2 is
> structurally unreachable on the current campaign, not merely pending**: the
> `ocaml_butterfly` sleeve's NAV went negative 2026-07-16 (sizing vs.
> measurement-base mismatch) and stayed there, permanently freezing `control_1n`
> at 6 rows — every Family-A verdict at the 2026-08-19 look will be
> non-evaluable under the pre-registered 30-row floor
> (`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`, #1615, merged
> 2026-08-01). A follow-up six-leg panel unanimously voided the earlier Path-M
> default: **Path R (fix the dx sizing producer, then run a successor
> campaign) is now the default disposition** — ⚠️ the "§8-terminate" phrasing
> this line originally carried is RETRACTED (2026-08-17): the frozen protocol
> defines no termination path, so no ruling can execute one; the ~Aug-8 conversation decides *how*, not *whether*.
> The Aug-19 date itself is unchanged; what it yields is **CONTINUATION /
> C-d** (2026-08-17 correction — every non-kill-path sleeve is non-evaluable,
> which §5 states blocks the FALSIFIED branch). #1593's deploy-postcondition
> fix has since merged and deployed; #1617 (kill-eval silently empties past 10
> active strategies) remains open as a near-term follow-up, not a gate on the
> date.

## How to read this

- **SemVer = operational stability**, not API contract (a major = an operational-trust
  contract is crossed; see `docs/RELEASE.md` and `CHANGELOG.md`).
- Planned in **Now / Next / Later** horizons. **Scope + soak gated** — order is
  committed, dates are not (you cannot time-box a 30-day soak).
- **The rule that governs every addition below:** a technique enters as a
  **tournament challenger, never a production default.** It must beat the
  incumbent on a *deflated, leakage-purged, multiple-testing-aware* metric (DSR /
  PBO / CPCV) before promotion. This is what lets us indulge interesting ideas
  safely — the gate is the adult in the room.

## The trust ladder (majors)

| Version | Proves | Capital posture | Earned when |
|---|---|---|---|
| **v1.0.0** ✅ | GA-grade autonomous *operations* | paper + small live equities | shipped 2026-06-15 |
| **v1.x** | each minor flips one DL/RL gate frozen→live, one risk surface at a time | paper/shadow | per-rung exit + soak |
| **v2.0.0** | **model-trust**: the learned brain is the trusted live *decision-maker* | paper/shadow (capital still ADR-005 gated) | ADR-019 checklist green |
| **v3.0.0** | **capital-trust**: real money at scale | **live capital** | Sibyl has *demonstrably made money* in shadow (pinned PnL gate) + real-money operational preconditions met |

This is the crawl-walk-run / shadow-mode rollout: model decides-but-nobody-acts →
model is the live decision-maker but a guardrail holds the purse → model holds the
purse. Each rung up is a major because each crosses an operational-trust contract.

## v1.x minors (dependency ladder, increasing blast radius)

Every rung promotes only to **shadow/paper**; live capital stays ADR-005 gated until v3.

### v1.1 — Trustworthy evaluation + finish the flywheel · blast: none (substrate)
*The integrity block leads, because you cannot promote DL experts on a leaky
scorer — honest evaluation is prerequisite to the entire DL line.*

**Integrity block (lateral-scan findings — fix first):**
- **Label-overlap purge** ✅ **shipped (#954)** — purge/embargo gap ≥ target horizon
  at the `_walk_forward_split` seams (train→val effective for v7; val_cal→test
  INFEASIBLE at the 252d horizon and now **fail-closed** — it raises
  `PurgeInfeasibleError` instead of returning the unpurged set (#2185). Making
  that seam feasible is a modeling change, still tracked as Follow-up 0; the
  val_es→test seam is #2143).
- **Uniqueness weighting** ✅ **shipped (#958 trainer weights + #959 honest DSR
  `n_observations`)** — per-ticker AFML uniqueness in training; effective-round-count
  (not ticker-count-sum) for the tournament DSR.
- **Cumulative trials counter** ⏳ **in progress** — DSR `n_trials` (+ the Šidák
  auto-promote bar) must count the flywheel's *cumulative* search, not just ≤10
  active challengers (a monotonic counter in tournament state).
- **Survivorship bias** ⏸️ **bounded & deferred (2026-06-16).** Exposure is material
  (~8–10% of the cross-section time-averaged, ~16–20% at window start), but: (a) the
  bias is largely *common-mode* — it cancels in the relative challenger-vs-v7
  comparison the flywheel promotes on; (b) the live `festina_ic_backtest` forward-walk
  is already survivorship-free (the trust anchor); and (c) **no free delisted-price
  source works** (yfinance returns empty for delisted names; Stooq is JS-walled), so a
  precise fix needs **paid** data (~$30–50/mo). Treat the headline `IC=0.139` as a
  **survivor-inflated upper bound** (ADR-028 has since RETIRED 0.139 outright as a
  per-ticker-phase artifact — headline is now 0.0474 / IR 1.331, gate bar 0.0563 / 1.88;
  survivorship remains a separate, still-open bias) and anchor on the live walk; the PIT-membership +
  delisted-join fix is deferred until an absolute historical IC level is load-bearing.
- *(Trust anchor — confirm, don't fix: `festina_ic_backtest.py` scores logged
  live predictions and is leak-free/survivorship-free by construction. Anchor
  confidence on the live forward-walk, not the historical reconstruction.)*

**Finish the flywheel** (gmk-grounded 2026-06-16 — the audit was stale; live state below):
- ⏳ **Prove the loop closes** (in PR) — `tests/unit/research/test_loop_closes.py`
  proves the full register → differentiated-score → leaderboard → auto-promote →
  `shadow_production` path closes with **no dead links**; `scripts/seed_equities_challenger.py`
  seeds a real *computable* `feature_subset` challenger into the live flywheel
  (runbook: `docs/runbooks/seed-equities-challenger.md`).
- ✅ **Slice 2/3 — shipped.** `_equities_scorer` (`tournament_registry.py`) now
  trains a cheap variant on-demand for a `feature_additions` challenger (cached
  in `models/<challenger>/` via atomic staging+rename), points `model_dir` at it,
  and scores *that* — so an additions hypothesis can finally beat v7 on merit
  instead of scoring the byte-identical parent. Fail-soft (a training error or an
  un-materializable addition scores the parent baseline + stamps `RoundResult.notes`
  so the fallback is visible in tournament state, not just logs); a slice-3
  materializability guard blocks scoring a silent parent-clone. So an
  on-prod auto-promotion is now *achievable* for a hand-/catalog-seeded additions
  challenger that beats v7. (Deferred fidelity nuance: a 1-of-N partial
  materialization credits the whole hypothesis.)
- ✅ **Synthesizer emits computable features — shipped.** The autonomous arm now
  proposes COMPUTABLE features, not prose: the weekly synthesizer prompt is
  grounded in the real catalog (`extractor ∪ v7`); the hypothesis→tournament
  bridge validates proposals at emission (drops non-computable names, skips no-op
  clones — feature-proposing origins only); and `propose_underused_equities_features.py`
  deterministically sweeps v7's 254 under-used features into computable
  `feature_additions` challengers. New `feature_catalog.py` oracle. With slice 2/3,
  **the autonomous merit-promotion loop now closes end-to-end** (synthesizer/proposer
  → computable challenger → train-on-demand → leaderboard → auto-promote-to-shadow).
- ✅ **Anomaly arm emits computable challengers — shipped (2026-06-17).** The
  hyp→tour bridge derives a computable proposal for the anomaly origins: `feature_drift`
  → ablate the drifting feature (`feature_subset = v7 − {feature}`), `alpha_decay` →
  add the next under-used feature. Both are now feature-proposing (so #965's catalog
  validation + no-op guard apply); a drift on a non-v7 feature is a no-op. This closes
  the last producer that couldn't make a winnable challenger — every flywheel producer
  now emits computable challengers.
- ✅ **Approach C-A (formula features) — shipped (2026-06-17, experimental, flag-gated).**
  A pointwise `{name, formula}` becomes a real trained+scored column, computed in the
  ONE shared builder (`build_feature_row`) so train==score by construction (the gkx
  invariant). New `formula_features.py` (pointwise validator) + `equities_formula_vocabulary`;
  `ChallengerSpec.formula_features` threaded through train + score + the emission gate.
  Off by default behind `SIBYL_EQUITIES_FORMULA_CHALLENGERS`; v7 byte-unchanged.
  **Remaining: Phase B** — temporal formulas (`rolling_*`/`z_score`) via the matrix-level
  path (correct windows) + a symmetric cohort-score inject, once C-A shows signal.
- ✅ **Autopilot arm verified LIVE (gmk 2026-06-16):** `sibyl-autopilot-{retrain,canary}`
  are `enabled`/active in **system** scope and firing (retrain ran 2 days prior,
  7.1G/2h13m; canary nightly). The roadmap's "absent user-timers" was cross-scope
  drift, not dormancy. Real issue: 8 cross-scope **double-fire** units (incl.
  `dx-festina-writer` one-writer-invariant + the stale v8c timers) → cleanup in flight.
- **`equities_v8_use_meta_features` shadow soak: UNCONCLUDABLE** — label VOID (2026-09-01): the registered IC 0.158 / IR 1.221 / PBO 0.0 were measured on the RETIRED per-ticker-phase basis (ADR-028; `n_periods=148` is that basis's signature, `pbo_n_splits=0` makes the PBO vacuous), and the artifact `models/equities_v8_use_meta_features_2026-05-31` is MISSING from gmk and every surviving borg archive — unrecoverable, never re-scorable. Operator action pending: demote to `deprecated`. Corrected-basis question → `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` (pre-registered paired retrain; never a promotion). The v8c standalone soak machinery retirement (the double-fire cleanup above) stands; `MIN_PROMOTE_IC` re-pin remains a future step.

**Measurement-first foundation — the July 2026 arc (ADR-021 + ADR-023).** *The
integrity block above fixed the *scorer*; the July audit found the deeper problem —
there was nothing honest to score.* A flywheel audit + 7-model panel (ADR-021,
2026-06-28) established that the loop earns **$0 by construction**: its *actuation*
half auto-promotes a `shadow_production` label no live-order path reads, and its
*measurement* half couldn't even attribute a settlement to the model that produced
the prediction (`SettlementEvent` carried no model identity; per-domain streams
were starved). "Finish the flywheel" (above) built the *generative* machinery; this
is the *measurement* machinery that makes any of it trustworthy — and it is the true
body of v1.1.
- ✅ **Provenance keystone (#1115)** — `learning/alpha_event_ledger.py` (migration
  039) finally ties a *settlement* back to the `(model_id, model_version)` that made
  the *prediction*: `record_prediction` stamps identity at decision time (incl.
  unfilled WATCH/HOLD), `mark_settled` back-fills on resolve (replay-deduped,
  gross-vs-net honest).
- ✅ **Longitudinal scoreboard (#1118/#1122)** — `monitoring/scoreboard.py`
  computes per-`(model,version)` quality series off the ledger: binary
  Brier/log-loss/ECE/rank-IC for nfl/mlb/nhl + crypto event-level RPS, with
  bootstrap CIs, persisted to `model_performance_series` (the live-validation SoT
  that CLAUDE.md's *training* metrics are NOT). `measurement_health.py` adds
  observe-only cardinality/re-emission/accounting/freshness invariants.
- ✅ **Fast-domain honesty layer for crypto (ADR-023, #1199–#1226).** Per-strategy
  options **sleeve-NAV attribution** (`trading/sleeves/`, so dx-paper strategies
  sharing one Alpaca account get individual PSR series); an in-process
  **`ShadowForecaster`** (`execution/shadow_forecaster.py`) that scores a domain's
  `shadow_production` model on production's *own* tick/context under its own
  identity, enabling `scoreboard_pairs.py::crypto_paired_comparison_ledger`'s
  perfect same-tick paired RPS — wired into `live_confirmation`'s **mandatory** gate
  (#1205; `live_gate_mode` BOUND `mandatory`). 12 pre-registered strategy sleeves
  live with a `control_1n` 1/N falsification backstop, circular-block-bootstrap
  paired tests + per-run **BH-FDR**, an observe-only PBO sidecar, and structured
  (operator-gated) kill criteria.
- ✅ **Pre-registration protocol LOCKED (#1240,
  `docs/preregistration/2026-08-19-decision-protocol.md`).** BH q=0.10 per family
  per direction at an **Aug-19** look + monthly looks; Gate1 BH-p<0.10 + Gate2
  DSR≥0.95; preset freeze with a bounded amendment window. **This converts "does any
  of this have edge?" from a feeling into a pre-committed, multiple-testing-aware
  go/no-go.**
- 🔴 **First full measurement cycle recorded 2026-07-09** — 12/12 sleeve series
  wrote their first real return rows; `control_1n` logged day 1 then froze at 6
  rows on 2026-07-16 (`ocaml_butterfly` NAV went and stayed negative — sizing
  vs. measurement-base mismatch). **The 30-observation PSR floor will not lift
  for Family-A this campaign** — see the 2026-08-01 RCA
  (`docs/audits/2026-08-01-control1n-rca-and-m2-ruling.md`, #1615). ⚠️ This
  line originally read "§8 data-quality termination is the pre-registered
  disposition" — RETRACTED 2026-08-17, the protocol defines no such branch. The
  pre-registered disposition is CONTINUATION / C-d, and the way forward is a §9
  amendment authorizing a successor campaign, which does not wait on the look.

**Exit (restated 2026-09-26 by ADR-026's Amendment 2026-09-26, which is Accepted 2026-09-27):**
- **Versioning (operator decision).** The v1.1 line ships **per anchored domain**.
  - **v1.1.1 is weather.**
  - Later domains ship as v1.1.x (x ≥ 2), as an amendment binds each.
  - No v1.1.0 is cut.
- **The exit**, word for word as the amendment states it:

> v1.1.x exits when its bound domain's measurement is trustworthy — it is anchored to what the venue settles (R1–R4),
> and its pre-registered machinery has rendered at least one honest, multiple-testing-corrected verdict on a real model
> series — **and** that machinery has produced ≥1 gate-made promotion confirmed on forward evidence. For v1.1.1 the
> domain is weather.

You cannot promote a DL expert (v1.3+) on a `$0`-by-construction measurement — this rung is
the foundation everything above it stands on.
- **Mechanical form:** **ADR-026** (`docs/adr/026-v1.1-readiness.md`, Amendment 2026-09-26).
- **PENDING (scorecard PR-A):** re-binding `just release-check-v11` to weather. Until that
  merges, the command scores the pre-amendment bindings.

*History (superseded 2026-09-26).* The July-arc exit, quoted verbatim:

> v1.1 exits when the flywheel's *measurement* is trustworthy — i.e. the
> pre-registered **2026-08-19** decision produces at least one honest,
> multiple-testing-aware verdict on a real strategy/model series — **and** the
> flywheel has produced ≥1 merit-based auto-promotion end-to-end on prod.

- It bound the first leg to the options decision look, and the second to an mlb/sports
  promotion.
- Neither domain can anchor:
  - both are R1–R4 NOT INSTRUMENTED;
  - there is no look artifact on gmk;
  - mlb has had no production model since 2026-08-08.
- So the exit is re-bound, not quietly re-read, as ADR-026's own revisit trigger requires.

### v1.2 — Make the §5 gate honest · blast: substrate (keystone, right-sized) — ✅ SHIPPED 2026-06-17
- ✅ **Diversity measure** — `evaluate_adr005_preconditions` now requires the
  dl_expert cohort's predictions be decorrelated (mean pairwise Spearman < 0.95,
  `SIBYL_ADR005_DIVERSITY_MAX_CORR`), not just count≥5. Metric:
  `tournament.cohort_prediction_correlation` over `validator_outcomes.jsonl`,
  aligned on `contract_id`. Fail-closed; all 3 §5 consumers inherit it.
- ✅ **Serving + seeding already satisfied** — `SingleExpertPredictor` applies a
  `BetaCalibrator` (calibrated probs, live shadow); `seed_crypto_v17_cohort.py` was
  run and the cohort accrues Brier rounds with per-model `model_id_filter`.
- 🔴 **EMPIRICAL FINDING (the gate did its job):** the live v17 cohort
  (TFT/Mamba/iTransformer/KAN/WaveNet) is **0.987** mean pairwise correlation —
  five different architectures collapsed to near-identical predictions. So §5
  **correctly HOLDS**: stacking 5 copies of one signal gains nothing.
- **Surfaced v1.4 prerequisite — REFRAMED by measurement (2026-07-12).** The
  original read was "decorrelate the cohort until mean pairwise corr < 0.95." A
  signal-viability diagnostic (`scripts/diagnose_crypto_cohort_signal.py`, plan
  `docs/superpowers/plans/2026-07-12-crypto-v17-signal-viability.md`) run on
  523,800 real settled shadow rows says the blocker is **not** decorrelation and
  **not** absence of signal — it is **calibration**. Verdict:
  `RECALIBRATABLE_SIGNAL`. Every member has *negative* Brier-skill, but **3 of 5
  have statistically-significant positive rank-IC at Bonferroni α=0.01** (mamba
  +0.173 CI[0.133,0.229]/AUC 0.609; itransformer +0.120; wavenet +0.081). The
  cohort *ranks* contracts with real signal but on the wrong probability scale —
  e.g. mamba serves a mean prob 0.067 vs a 0.295 base rate. So the DirichletStacker
  re-enable (v1.4) is blocked by **miscalibration, recoverable via recalibration**,
  not by five-copies-of-one-signal redundancy. **⏳ Open v1.4 prerequisite: recalibrate
  the cohort (why are served probs miscalibrated despite `cohort_training`'s
  BetaCalibrator? refit, re-measure Brier-skill), then re-assess diversity — 0.987
  correlation among genuinely-skilled-but-miscalibrated members may itself relax once
  the scale is fixed.**
- **Exit:** ✅ §5 passes on a *diversity-enforced* basis (the gate is honest); it
  now reports the truth (cohort not yet diverse) instead of a false pass.

### v1.3 — The learned hedge · blast: risk-reducing
*Lowest-stakes learned model in production. Gate currently HOLDS by design.*
- Implement ADR-012-addendum D1→D3 phasing; run `run_deep_hedger_cycle.py` per
  underlying so OOS CVaR95 beats the analytical BS baseline.
- Wire the D4 `greeks_stress.passes_stress_gate` prereq into the promotion path
  (currently an unwired library method).
- Ship NN weights via the single chokepoint (`promote_if_gated`).
- **Exit:** deep-hedger NN active on ≥1 underlying, gate-passed, soak shows the
  CVaR reduction target with the stress-gate green.

### v1.4 — The ensemble alpha brain · blast: alpha-generating
- Retrain `dirichlet_stacker.json` on the DL-expert input vector; accrue ≥30
  settled obs / ≥2 rounds so the Brier-skill gate passes; flip
  `SIBYL_CRYPTO_STACKER_ENABLED=1` on the crypto **paper** service; add a
  stacker-gate status surface.
- **Exit:** DirichletStacker engaged in shadow cross-domain, Brier-gate green,
  calibration verified, signals not yet routing live capital.

### v1.5 — The learned execution · blast: order-path
- Build the inference consumer (wire `RLExecutionAgent` into `TradeExecutor`/
  `LiveTrader`); stand up the LOB corpus (≥30 days); train vs Almgren-Chriss with
  implementation-shortfall metrics; shadow-eval harness; define promotion sign-off.
- **Exit:** PPO execution agent is the live execution decision-maker (capital still
  paper/shadow), beating the AC baseline on shadow shortfall.

### → v2.0.0
Cut when **ADR-019**'s exit checklist is green.

## The v3 gate (stub — pin during v1.x)

v3 = real money. Two halves, both required:
1. **Demonstrated-PnL threshold** (the single most important number in the plan):
   *shadow/paper PnL beat benchmark by ≥X (risk-adjusted) over ≥N settlement events
   across ≥M domains, no soak-resetting incident.* Pin X/N/M during v1.x once the
   flywheel produces real PnL series; `check_v9_metafeats_soak.py` is the template.
2. **Real-money operational preconditions** (named now so they aren't discovered
   late): tax-lot accounting + wash-sale tracking; PDT / regulatory constraints;
   broker reconciliation at live scale; legal/entity structure. None are modeling
   work; all gate live capital.

## Now / Next / Later

- **Now** — v1.1, in its *measurement* phase, re-bound on 2026-09-26 to one anchored
  domain: **v1.1.1 = weather** (ADR-026 Amendment 2026-09-26, Accepted 2026-09-27).
  - **Shipped:** the integrity block + flywheel-finish (June); the honest-measurement
    substrate (July: ADR-021 scoreboard/ledger + ADR-023 fast-domain honesty layer).
  - **The gating events:**
    - weather anchoring (R3 after #2358's restatement; R4, whose fixtures are not yet designed);
    - the bar-v3 weekly rounds. M1–M3 can first pass Mon 2026-10-12. M4 can first pass
      ~2026-11-02 at best, if the Oct 19 flip runs on S2′ code (#2379, merged 2026-09-26).
  - Nothing downstream is trustworthy to promote until they land.
  - *(Superseded 2026-09-26: the 2026-08-19 options decision look as the gating event.)*
- **Next** — (a) **recalibrate the v17 DL cohort** (NOT decorrelate — the
  2026-07-12 diagnostic proved the cohort has real rank signal, AUC up to 0.61,
  destroyed by a broken probability scale; see v1.2/v1.4). First step: find why the
  served probs are miscalibrated despite `cohort_training`'s BetaCalibrator, refit,
  re-measure Brier-skill; (b) the highest-leverage challenger-backlog items on the
  live money path (covariance-aware Festina sizing, μ-shrinkage, the closed TCA loop,
  VaR backtesting, LLM self-consistency); (c) after Aug-19, **v1.3 (the learned
  hedge)** — the lowest-blast-radius DL rung to light up first.
- **Later** — v1.3–v1.5; the DDT allocator (v2-era); foundation-model-as-stacker-slot;
  the remaining backlog; the consciously-skipped list stays skipped unless a trigger fires.

## Challenger backlog (from the 2026-06-15 lateral scan)

Each enters via the tournament. ★ = sits on the live money path. All are
laptop-fit and low/medium cost; all verified genuinely absent.

| Item | Lens | Cost | Where it slots |
|---|---|---|---|
| ★ Covariance-aware name sizing (λ·wᵀΣw) | allocation | low | Festina `ConvictionAllocator` SLSQP; ships dark at λ=0 |
| ★ μ-shrinkage for BL/Kelly inputs | allocation | low | port `pooled_alpha` pattern to the BL/Kelly μ path |
| ★ Closed TCA→cost-model loop + paper-vs-live recon | execution | low | ~50-line weekly autopilot job; attacks the #1 solo killer |
| ★ VaR/CVaR backtesting (Kupiec + Christoffersen) | risk | low | nightly batch validating the GPD CVaR gate |
| ★ LLM self-consistency / verifier on the Claude analyst | frontier | low | guard the most hallucination-prone input at source |
| ★ Model cards (git_sha+data+seed+env) + `seed_everything` | research | low | extend `register()`; ROCm determinism (`warn_only=True`) |
| ★ Train/serve-skew monitor (offline-IC vs live-IC) | research | med | wiring job; automates the "IC<0.08" revisit trigger |
| Carry as a return-predictive factor | alpha | low | diversifies the price-momentum tilt; data half-ingested |
| Overnight/intraday return decomposition | alpha | low | pure OHLC; orthogonalize vs existing momentum |
| Triple-barrier labeling | forecasting | low | directional/crypto/settlement strategies (not the v7 ranker) |
| COT/CFTC positioning | alpha | low | crowding read for the futures sleeve |
| Financial Turbulence / Absorption Ratio | risk | low | forward-looking systemic-risk gauge → Kelly scale |
| Risk-contribution diagnostic (Euler/ERC report) | allocation | med | "where is my variance coming from" |
| Flip TabPFN on | forecasting | trivial | already wired — optional dep install |
| Data-lineage freshness view + negative-result registry | research | low/med | stop re-burning GPU on dead ends; attribute stale sources |

## The Dirichlet / EDL thread

- Sibyl is **already Dirichlet at the combine layer** (the `DirichletStacker`, v1.4).
- **EDL (evidential heads on the DL experts) — DOWNGRADED to optional/defer.** An
  independent adversarial pass judged it lower-value than first thought: the
  existing **conformal + Venn-Abers + beta-calibration** layer is the more robust,
  *distribution-free*, lower-maintenance route, and EDL adds training fragility for
  marginal benefit. Revisit only if a specific DL expert needs *intrinsic* (not
  post-hoc) uncertainty for internal routing.
- **DDT (Dirichlet-RL allocator) — v2-era StrategyTournament challenger, aimed at
  large-N *intra-domain* allocation** (the SLSQP conviction book / many-contract
  crypto sleeve), **not** the low-dim cross-domain book split (where Black-Litterman/
  HRP are unbeatable and a learned policy would overfit). Reuses the deep-hedger
  train-Python/serve-OCaml split. The simplex's Aitchison geometry is why the
  Dirichlet formulation avoids softmax pathologies and why the tradability mask
  (αᵢ→0) is a clean sub-simplex projection.

## Consciously skipped (deliberate non-decisions)

Recorded so these are choices, not oversights. Revisit only if the named trigger fires.

| Technique | Why skipped (for this operator) |
|---|---|
| Standalone end-to-end RL portfolio agent (DDPG/SAC/TD3) | sample-starved, non-stationary, unvalidatable — the canonical frontier hype trap. Confining RL to *execution* + gated hedging is the correct architecture. |
| Multi-agent LLM "research firm" | API cost, non-determinism, supervision burden; the gated loop is the disciplined version. |
| Causal ML (double ML, causal forests) | research-grade, fragile on small samples; FF5 residualization + sector neutralization already get most of the de-confounding. |
| Vine copulas | the single multivariate-t copula covers the dominant co-crash effect; vines add fit fragility + babysitting. |
| NCO, CDaR optimization | bite at hundreds-of-assets scale; HRP+denoise + the covariance penalty cover a <100-name book. |
| BOCPD | overlaps the already-wired CUSUM + ADWIN; marginal value modest. |
| Standing tail-hedge overlay | negative-carry long-vol is hardest to run solo; impractical on a ~$100 book. → document as a playbook keyed to book growth. |
| Ticker-level alt-data | the useful sources are paid/scraping-heavy and fragile — wrong maintenance profile for a solo laptop. |
| Great Expectations / pandera | heavy dependency + second source of truth; extend the existing `feature_schema` guard instead. |
| EDL heads | see Dirichlet thread above — post-hoc calibration is the better engineering choice. |

## Blind-spot flags (recorded as preconditions, no near-term work)

- **Operational single-point-of-failure** — everything runs on one NucBox (gmk).
  Disk failure / box death / offsite backup / disaster recovery / secrets recovery
  are a higher-probability ruin event than any modeling error. *Flagged; becomes a
  hard precondition before v3 scales real capital.*
- **v3 real-money operational prerequisites** — tax-lots, wash sales, PDT/reg,
  broker reconciliation at scale, legal/entity. *Explicit v3-gate items (above).*
- **Security/credential surface** — exposed dashboard + API keys. Partially covered
  (two-layer dashboard auth, the chat_ops cred-leak lesson). *Watch-item.*

## Patch line (1.0.x) — runs in parallel

Stabilizes what shipped, never folded into a DL minor: **GA-FU-1** (`models/`
untrack), **GA-FU-2** (earnings overlay), **GA-FU-3** (vol-strategy soaks),
**#944** (worktree-path bug), **#940**.

## The discipline (how decisions get made here)

1. **Enters as a challenger, never a default** — the gate adjudicates useful-vs-interesting empirically.
2. **Deflated, leakage-purged, multiple-testing-aware metrics** — DSR/PBO/CPCV; the v1.1 integrity block makes these honest.
3. **Verify live state before repo-derived plans** — docs understate shipped state; grep/run before claiming absence.
4. **Ablate one knob at a time** — the v8-levers lesson; stacked changes hide which one helped (or hurt).
5. **Anchor confidence on the live forward-walk**, not the historical reconstruction.
