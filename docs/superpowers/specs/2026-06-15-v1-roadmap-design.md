# Design Spec: Sibyl v1 Roadmap (v1.0 → v2.0 → v3.0)

- **Date:** 2026-06-15 (day v1.0.0 GA shipped)
- **Status:** Realized 2026-06-15 in `docs/ROADMAP.md` (canonical living plan) + `docs/adr/019-v2-ga-readiness.md` (v2 gate) + the `docs/RELEASE.md` major-semantics fix. This spec is the design-rationale record; the ROADMAP is the superset (it also folds in the post-spec Dirichlet/EDL triage with the EDL downgrade, the lateral-scan integrity block → front of v1.1, the challenger backlog, the consciously-skipped list, and the ops/v3 blind-spot preconditions).
- **Author:** raold (with Claude Code)
- **Supersedes:** the `RELEASE.md` "major = GA milestone" semantics (now spent on v1.0.0)
- **Derives into:** `docs/ROADMAP.md`, `docs/adr/019-v2-ga-readiness.md`, a `docs/RELEASE.md` fix, and (later) a v3 PnL-gate ADR
- **Superseded (v8 soak item, 2026-09-01):** the `equities_v8_use_meta_features` shadow is label VOID (2026-09-01; artifact lost, retired-basis metrics — see `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md`); the soak cannot conclude.

---

## 1. Context

v1.0.0 shipped today — GA-grade *autonomous operations*: the 7-domain platform,
the Festina production loop, the learning flywheel, GA release machinery
(`just release-check` against ADR-006's 12 criteria), and the autonomous dev loop.
What v1.0.0 did **not** do — deliberately — is let *learned* models run anything.
Every deep-learning / RL capability in the tree is frozen behind a gate by design.

This spec answers two questions, in the professional release-planning idiom
(define-the-finish-line-first, then discover the work):

1. What is the roadmap for the rest of v1?
2. What earns v2.0.0 — and then v3.0.0?

It is grounded in a HEAD-state audit (2026-06-15, workflow `wf_5545d9a9-d01`,
5 gates each adversarially verified at high confidence), **not** in the stale
2026-06-09 flywheel audit.

## 2. Decisions locked (interactive brainstorm, 2026-06-15)

| Decision | Choice | Rationale |
|---|---|---|
| **SemVer meaning** | Operational stability, not API contract (unchanged from CHANGELOG.md:3-6) | Closed-source internal trading system; "stability" = production-grade autonomous-operation guarantees |
| **v2.0.0 north star** | **DL/RL brain goes live** | Cashes out the single largest pile of deliberately-deferred work |
| **Capital posture at v2** | **Model-trust, capital still gated** | v2 = learned models are the trusted live *decision-maker*; real capital stays behind ADR-005 `/promote_from_shadow` |
| **v3.0.0** | **Capital-trust: real money at scale** | Earned only once Sibyl has *demonstrably made money* in shadow |
| **Cadence** | **Scope + soak gated**, planned Now/Next/Later | The only honest model when releases gate on multi-week soaks |
| **v1.x slicing** | **Dependency ladder** (one risk surface per minor) | Matches the fail-closed, soak-gated, one-change-at-a-time culture |

## 3. The trust ladder (majors)

```
v1.0.0  ✅  GA-grade autonomous OPERATIONS       [paper + small live equities]
   │
   │   v1.x — flip the DL/RL gates frozen→live, one risk surface at a time
   ▼
v2.0.0  →  MODEL-TRUST: the learned brain is the  [paper/shadow — capital still
           trusted live DECISION-MAKER            ADR-005 gated]
   │
   │   prove it: demonstrated shadow PnL beats benchmark over N settlements
   ▼
v3.0.0  →  CAPITAL-TRUST: real money at scale     [LIVE capital]
```

This is the canonical **crawl-walk-run / shadow-mode** rollout for autonomous
systems: model decides-but-nobody-acts → model is the live decision-maker but a
guardrail holds the purse → model holds the purse. Each rung up is a major
because each crosses an *operational-trust contract*, not because an API broke.

## 4. Audit grounding (HEAD = v1.0.0, commit 8e85acce)

Five gates, all verified `confirmed` at high confidence:

| Gate | State | Binding fact |
|---|---|---|
| Flywheel plumbing | `partial` | `/promote_from_shadow` exists (#832); autopilot is a real train→backtest→gate→promote pipeline with enabled timers; settlement→tournament→leaderboard→auto-shadow wired (#812/#835/#838/#853). One merit gap: equities `feature_additions` challengers score == parent v7 (challenger_trainer slice 2/3 deferred). |
| Tournament + v8 soak | `partial` | Fair scoring shipped (no median-fill: `backtest.py:195-222`; "can't reproduce 0.139" *refuted* as a bug — it was a metric-scale error, fixed #567/#818). v8_use_meta_features shadow soak **not concluded**; v8c was concluded=reject. |
| Deep hedger NN | `frozen_by_design` | Ran in-process: `count_dl_experts()==0` → gate returns `insufficient_dl_experts`. CVaR + settlement criteria pass when supplied. No NN weights anywhere; every host on analytical BS baseline. D4 `greeks_stress` prereq exists but is an unwired library method. |
| DirichletStacker | `frozen_by_design` | TWO gates: the shared §5 *count* gate (`adr005_gate.py`) vs a separate crypto *Brier-skill* gate (`stacker_gate.py`). Flag `SIBYL_CRYPTO_STACKER_ENABLED` set nowhere (default off); no crypto tournament state. **"Diverse" is never measured — genuine spec-vs-code gap.** |
| PPO RL execution | `frozen_by_design` | Complete pure-numpy PPO scaffold, fully dormant — zero call sites in `TradeExecutor`/`LiveTrader`; no inference consumer (the "OCaml RL executor" is intended-not-built); no LOB corpus; training timers disabled by default. The `PPOStrategyTuner` wired into LiveTrader is a *different* artifact (tunes strategy params, not execution). |

### 4.1 The keystone — and its resolution (gmk verified 2026-06-15)

All three frozen gates (hedger, stacker, PPO) share one precondition —
ADR-005 §5 `count_dl_experts() ≥ 5`. The audit measured **0** at HEAD, but that
was the *empty gitignored local registry* (ADR-011, PG is SoT). A live read of
gmk PG resolves it:

```
$ ssh gmk … SIBYL_REGISTRY_BACKEND=pg python -c "from sibyl.learning.adr005_gate import count_dl_experts; print(count_dl_experts())"
5
```

**The §5 count gate is already GREEN on prod.** The v17 cohort
(`cohort_training.py`: TFT/Mamba/iTransformer/KAN/WaveNet, each tagged
`dl_expert`) is trained and registered. So the shared precondition for hedge,
stacker, and execution is *met count-wise* — the keystone is largely **done**,
not pending.

What remains is **not** "train the cohort." Two residuals survive:

1. **The diversity gap (genuine spec-vs-code).** `count_dl_experts()` checks only
   a *count* — the §5 gate would read `5` even if all five were near-identical.
   ADR-005 says "≥5 *diverse* experts"; nothing measures diversity. Trusting
   these five as the basis for live decisions (v2) means the gate must actually
   *enforce* diversity, not assume it.
2. **The consumers aren't lit.** count=5 unblocks the *gate*, but the hedger
   still has no NN weights, the stacker's flag is off + crypto tournament unseeded,
   and the PPO agent has no inference consumer. Those are the per-rung bodies of
   v1.3/v1.4/v1.5.

This shrinks v1.2 to a small "make the §5 gate honest + verify the cohort serves
+ seed the crypto tournament" rung (see §5).

## 5. The v1.x minor ladder (refined: 5 rungs)

Ordered by *increasing blast radius*: substrate (no live change) → risk-reducer →
alpha-generator → order-path actor. Every rung promotes only to **shadow/paper**;
live capital stays ADR-005 gated until v3.

### v1.1 — Finish the flywheel  ·  blast: none (substrate)
*Most of this already shipped; the stale audit overstated the work.*
- Wire equities `feature_additions` train-on-demand (`challenger_trainer.py`
  slice 2) into `tournament_round.py` so additions-hypotheses score a real
  trained variant instead of falling back to byte-identical parent IC; add the
  slice-3 materializability guard.
- Conclude the `equities_v8_use_meta_features` shadow soak: accumulate ≥8
  adjusted-metric walk-forward rounds, re-pin `MIN_PROMOTE_IC` (~0.05 adjusted),
  reach a decision-grade promote/demote verdict.
- Light up the dark anomaly sensors (`alpha_decay`/`flash_crash` produced 0
  tickets in 30d) so the anomaly arm isn't ~96% settlement-loss.
- **Runtime-verify on gmk** (not provable from the checkout): retrain/canary/
  settle-outcomes/tournament timers enabled+active; ≥1 *genuine* (non-test)
  shadow→production canary promotion; the HYPOTHESIS-ticket backlog draining.
- **Exit:** the flywheel demonstrably produces ≥1 merit-based auto-promotion
  end-to-end on prod, and the equities additions-arm can win on a real signal.

### v1.2 — Make the §5 gate honest  ·  blast: substrate (KEYSTONE — right-sized)
*The cohort already exists (`count_dl_experts()=5` on gmk, verified 2026-06-15);
this rung hardens the shared precondition and lights the consumers' fuse.*
- **Close the spec-vs-code gap:** implement an actual diversity / prediction-
  decorrelation measure and add it to the §5 gate, so "≥5 *diverse*" is enforced,
  not assumed (today only count is checked — five correlated experts would pass).
- Verify the five `dl_expert`-tagged models genuinely *serve* calibrated
  probabilities in production (not merely registered).
- Seed the crypto tournament (`seed_crypto_v17_cohort.py`) so the cohort can
  accumulate Brier-skill rounds (prerequisite for v1.4's stacker gate).
- **Exit:** §5 gate passes on a *diversity-enforced* basis; experts confirmed
  serving; crypto tournament accruing rounds.
- *Note:* now that count=5, this is the smallest DL rung — it could fold into
  v1.1 if you prefer fewer releases. Kept separate here because the diversity
  measure is a gate-correctness change all downstream rungs depend on.

### v1.3 — The learned hedge  ·  blast: risk-reducing
*Lowest-stakes learned model in production — worst case it over-hedges.*
- Implement ADR-012-addendum D1→D3 phasing (wire `EquityIndexBetaHedge` to the
  canonical `book_state`; route hedger paper execution through
  `RiskManager.check_signal`; run the NN in shadow vs analytical, fail-closed).
- Run `run_deep_hedger_cycle.py` per underlying (BTC/ETH/SPY/ES) so staging
  weights + eval exist and OOS CVaR95 beats the analytical BS delta hedge.
- **Wire the D4 prereq:** add `greeks_stress.passes_stress_gate` /
  `hedging_efficiency` into the promotion path (currently an unwired library
  method) — ADR-012 requires a Greeks-aware stress pass *in addition* to CVaR.
- Ship NN weights via the single chokepoint (`promote_if_gated`).
- **Exit:** deep-hedger NN active on ≥1 underlying, gate-passed, with a soak
  showing ≥X CVaR reduction vs the analytical baseline and the stress-gate green.

### v1.4 — The ensemble alpha brain  ·  blast: alpha-generating
*Now a learned model picks the bets (shadow).*
- Retrain `dirichlet_stacker.json` on the now-available DL-expert input vector
  (it was trained on 16 inputs; production fed only `{ml,bs}` — the calibration-
  drift hazard the gate guards against).
- Accumulate ≥30 settled observations / ≥2 scored tournament rounds so a v17
  member beats the measured v16b Brier baseline → the Brier-skill gate passes.
- Flip `SIBYL_CRYPTO_STACKER_ENABLED=1` on the crypto **paper** service.
- Add a stacker-gate status surface (dashboard/CLI) so soak progress is
  observable (`insufficient_rounds → insufficient_samples → passed`).
- **Exit:** DirichletStacker engaged in shadow cross-domain, Brier-gate green,
  calibration verified, signals logged but not yet routing live capital.

### v1.5 — The learned execution  ·  blast: order-path
*Biggest greenfield rung — a learned model touches the order path.*
- Build the inference consumer: wire `RLExecutionAgent.select_action` (or
  `RLExecutionScheduler`) into `TradeExecutor`/`LiveTrader` (decide Python-side
  load vs building the OCaml `Rl_execution` consumer the CLI comment references).
- Stand up the LOB training corpus (≥30 distinct days/symbol) so
  `check_corpus_readiness()` returns ready.
- Train vs a TWAP/Almgren-Chriss baseline with implementation-shortfall metrics
  (replace the scaffold "light eval").
- Shadow-evaluation harness: decisions logged, not enacted, compared to the
  heuristic executor before flipping to the live decision-maker (capital paper).
- Define the promotion sign-off (metric bar: shortfall improvement, fill-rate,
  slippage) — there is no operator gate for execution-agent shadow→live today.
- **Exit:** PPO execution agent is the live execution decision-maker on the order
  path (capital still paper/shadow), beating the AC baseline on shadow shortfall.

### v2.0.0 — DL/RL is the trusted default
Cut when ADR-019's exit checklist is green (§6).

## 6. The gate documents (the professional core)

### ADR-019 — v2.0 GA readiness (write *now*, before v1.1)
Models on ADR-006's pattern (numbered criteria + a `release-check` extension).
Draft exit criteria:
- C1–C5: each v1.x rung's exit met (flywheel merit-promotion; ≥5 diversity-
  enforced experts; learned hedge active+gated; stacker engaged+gated; learned
  execution live decision-maker).
- C6: the learned brain is the **default** decision-maker on the primary surface
  (equities + futures), with the analytical path demoted to fallback.
- C7: a soak window (≥30d) with no P0/P1 incident on the learned path.
- C8: the **v3 shadow-PnL instrumentation is live and reporting** (so v3's gate
  has data the moment v2 ships).
- C9: ADR-005 capital asymmetry intact — no learned component can route live
  capital without `/promote_from_shadow`.

### v3.0 PnL gate (ADR, stubbed now, threshold pinned during v1.x)
The single most important number in the plan — converts "can I make money with
Sibyl?" from a feeling into a measured go/no-go:
> shadow/paper PnL beat the benchmark by ≥X (risk-adjusted) over ≥N settlement
> events across ≥M domains, with no soak-resetting incident.

The `check_v9_metafeats_soak.py` kill-switch harness (4-week, IC-baseline floor)
is the template; the v3 bar is its PnL analogue. Pin X/N/M during v1.x once the
flywheel is producing real PnL series.

## 7. Patch line runs in parallel

`1.0.x` absorbs GA stabilization — **GA-FU-1** (`models/` untrack), **GA-FU-2**
(earnings overlay), **#944** (worktree-path bug), **#940** — as *patches*, never
folded into a DL minor. Keeps each minor's theme clean. This mirrors the standard
`release/1.0` stabilization-branch-in-parallel-with-`main`-features practice.

## 8. Artifacts to produce (derive from this spec)

1. `docs/ROADMAP.md` (new) — the trust ladder + the 5-rung v1.x ladder in
   Now / Next / Later form. *Sibyl has no forward roadmap doc today — this is the
   actual gap.*
2. `docs/adr/019-v2-ga-readiness.md` — the v2 exit-gate scorecard (§6).
3. `docs/RELEASE.md` fix — replace lines 11-12's "major = GA milestone" with the
   post-1.0 trust-ladder semantics (major = crosses an operational-trust
   contract: model-trust at v2, capital-trust at v3).
4. (Optional, per established ADR practice) stub ADRs per rung as each leaves the
   Later horizon — e.g. ADR-020 flywheel-finish, ADR-021 DL-expert-cohort +
   diversity measure.

## 9. Open questions / verifications

1. ~~**gmk live `dl_expert` count**~~ **RESOLVED 2026-06-15: `count_dl_experts()=5`
   on gmk PG.** §5 count gate green on prod; v1.2 right-sized to the
   diversity-measure + verify + seed rung (§5).
2. ~~**v8 soak status**~~ **RESOLVED 2026-06-15:** gmk shows `equities_v7`=production
   and a 147-feature `shadow_production` (the v8 meta-features model), still
   soaking — confirms the v1.1 "conclude the soak" item.
3. **gmk flywheel runtime proof** (v1.1 exit, still open): timers enabled+active;
   ≥1 genuine (non-test) shadow→production canary promotion since the fixes
   landed; HYPOTHESIS backlog draining.
4. **Pin X/N/M** for the v3 PnL gate (deferred into v1.x once PnL series exist).
5. **Registry hygiene (incidental):** gmk PG holds heavy experimental/test
   clutter (dozens of `experimental` crypto rows + obvious test fixtures like
   `few_1`/`old_exp_0`). Not on the v2 critical path, but a `models/CLEANUP_POLICY`
   sweep would make `model list` legible. Track as a patch, not a minor.

## 10. Non-goals / YAGNI

- No live-capital scaling work in v1.x — that is v3 by definition.
- No new domains or exchanges on the critical path (v2 is about the *brain*, not
  breadth). Breadth work, if any, rides separate minors and does not gate v2.
- No standalone retail options market-taking (retired per ADR-002 §1).
