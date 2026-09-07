# ADR-002: Festina Operating Discipline

**Date:** 2026-04-18
**Status: SUPERSEDED — read ADR-004 and ADR-005 first.**
**Amended by ADR-028 (2026-08-04):** the Equities v7 figures 0.139 / IR 1.056 cited in §2 and the §5.1 revisit bands (0.111 / 0.08) derived from them are on a RETIRED basis (v7 rebaselined 0.0474 / IR 1.331; gate bar 0.0563 / 1.88).

**Amended 2026-09-02 (operator decision; panel F20, 7/7, raw legs `.claude/handoff/2026-09-02/vs10s8_vs15_panel_consult_F20.md`; persisted-row wording panel F21; corrected 2026-09-05/07 on PR #2091's review rounds):** the HALT band's sentinel authority is SUSPENDED (`cli/equities_revalidate.HALT_AUTHORITY = False`; a withheld HALT exits **3**, its own code), the §5.1 bands stay at their RETIRED-BASIS values and are labelled so on every operator surface — a corrected-basis restatement was written on the same branch and **WITHDRAWN 2026-09-05** (ungoverned before TODOS VS-20 and an operator-signed pre-registration ID, and mis-scaled and mis-centred besides; see *Why the withdrawn restatement…* below) — and the unit that would have fired them was repaired: it had been invoking a command that does not exist, and its Slack post rendered through systemd's `%s`/`$?` rewrites, so no verdict could have reached systemd or Slack. Exit 3 is blessed in that unit (`SuccessExitStatus=0 3`; operator 2026-09-05, ratified 2026-09-07 by a 5/7 decision panel) and a failed unit pages via `OnFailure=sibyl-alert@%N.service`, so a runner that cannot start is not a silent quarter. `scripts/festina_ic_alert.sh` was recalibrated to a collapse-only interim (−0.02) in the same change, since its weekly 0.08 was the same retired number gating a different statistic. Evidence, bands and the re-arm condition are in **§5.1 AS SHIPPED** immediately below; this note is a pointer, not a second argument.

**§5.1 AS SHIPPED (2026-09-02, corrected 2026-09-05).** The revalidation bands are the RETIRED-BASIS pair, unchanged in value; what changed is their authority and their labelling:

| band | value | derivation | actuation |
|---|---|---|---|
| PASS | `>= 0.111` | **RETIRED BASIS** (v7's pre-ADR-028 0.139) | exit 0 |
| WARN | `[0.08, 0.111)` | **RETIRED BASIS** | exit 1, webhook; trading continues |
| HALT | `< 0.08` | **RETIRED BASIS** — every corrected-basis reading lands here | **exit 3, ADVISORY — paged and recorded, writes NO sentinel, trading continues** |

No p-value is claimed for the HALT band. An earlier draft of this table annotated it "p ≈ 3e-5 under the null"; that is a normal-tail probability for a 4-SE deviation of the WITHIN-run mean, and the quantity the gate classifies is a between-run retrain draw (below). It described a null this gate never samples, and it is withdrawn.

Reference = **0.0563**, v7's recipe retrained on `shared_calendar_cross_section`; IR 1.88, n = 50 periods × ~431 names, SE(mean) = 0.00424 = 0.0563 / 1.88 / √50 — IR is mean/sd of the per-period IC, so this is the *within-run* standard error of the 50-period mean, not a retrain noise floor. Recorded in `cli/equities_revalidate.THRESHOLD_BASIS` beside the constants with its derivation, **unspent**: the live bands are explicitly not derived from it (`live_bands_are_derived_from_this = False`), and spending it on a threshold requires VS-20 plus an operator-signed pre-registration ID.

*Why the withdrawn restatement was not a rescaling — and why it was withdrawn anyway.* The old bands were fixed ratios of 0.139116 (0.798 and 0.575). Transplanting those ratios would have put HALT at 4.75 SE below the reference purely because the corrected basis has a higher IR — importing strictness nobody chose. The intent behind 0.08 is unrecorded, so it was not reconstructed; the withdrawn restatement (PASS = ref − 2 SE = 0.0478, HALT = ref − 4 SE = 0.0394) was re-derived from a false-alarm budget instead. That derivation was itself wrong: its SE is within-run while the gate reads a retrain draw (below), its anchor 0.0563 is the largest draw on record — ≈1.8 across-draw sd above the operational mean — and replayed over every corrected-basis observation on gmk it PASSed none of nine. It stays on the record so the next attempt does not repeat it.

*The null was measured, and it failed.* On 2026-09-02, `sibyl equities revalidate --use-existing` against the live `models/equities_v7` returned `new_ic=0.047400 verdict=HALT exit_code=2` and wrote `/tmp/sibyl-dx/halt.json` — the gate halted a healthy book at the model's own recorded performance. It had never fired only because `sibyl-equities-revalidate.service` invoked a command that does not exist (`sibyl revalidate-equities`; the real one is `sibyl equities revalidate`). Under the bands as shipped the same input still classifies HALT — but exits 3 and writes no sentinel, because the containment is `HALT_AUTHORITY`, not the band. That failure was not marginal: VS-10's trial measured a single corrected-basis retrain draw at sd ≈ 0.03, so against the retired 0.08 a **healthy** draw landed in the HALT band with p ≈ 0.85 (Φ((0.08 − 0.0474)/0.030), centred on the deployed artifact; ≈0.72–0.79 centred on the 0.0563 reference) — the 2026-10-01 quarterly fire was a scheduled false halt, not a risk of one.

**The HALT band is DISARMED, deliberately, until the retrain distribution is measured — halt authority SUSPENDED by operator decision on panel F20 (7/7), 2026-09-02.** The SE above (0.00424) is the standard error of the mean IC across 50 periods *within one training run*. But the scheduled unit runs without `--use-existing`: it retrains and classifies a single fresh model's headline `rank_ic`, a draw from a different and much wider distribution. That distribution is already recorded — the operational corrected-basis draws of this same recipe are the weekly retrains **−0.0503** (08-08), **−0.0173** (08-15), **+0.0256** (08-22), **+0.0144** (08-29) from `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` §2, plus **+0.0425** (09-05, harvested from gmk after that doc was filed); the gate bar 0.0563 is the reference the withdrawn restatement was measured *from* and is deliberately not pooled with them. Their sample sd is **0.0369** (n = 5, ddof = 1, computed at import as `HALT_ACTUATION_BASIS["across_draw_sd"]`; #2113 reports 0.0342 over the first four weeklies, 0.0278 over the three frozen-store seeds, and 0.0440 / 0.0462 for the two censuses in quadrature — each figure's derivation is recorded beside it in `HALT_ACTUATION_BASIS["measured_retrain_dispersion"]`) — roughly 9× the within-run SE. **Every one of the five classifies HALT** — `n_draws_classified_halt` is *derived* from the live rule, never stored, and `test_EVERY_operational_draw_WOULD_have_halted_if_armed` replays it — so an armed band would have stopped live trading on ordinary retrain noise.

The 2026-09-02 null check above did not catch this because it used `--use-existing`, which scores the stable deployed artifact: the right control, measured on the wrong distribution. So `cli/equities_revalidate.HALT_AUTHORITY` is `False` — the verdict is still computed, persisted and paged (exit 3), but writes no `/tmp/sibyl-dx/halt.json` and stops nothing. The actuating path (exit 2 + sentinel) is retained and test-exercised rather than deleted, so re-arming is not enabling untested code.

*Why the withheld HALT gets its own exit code.* A suspended HALT is **exit 3**, not the WARN exit 1. Collapsing it into WARN would recreate, one step removed, the defect this amendment exists to fix: Typer's exit 2 already meant both "HALT" and "no such command", which is how a broken invocation could render in Slack as a trading halt. One code carrying two meanings leaves neither the operator nor `scripts/equities_revalidate_cycle.sh` able to distinguish a genuine WARN band from a withheld HALT. The persisted `model_revalidations` row carries the same requirement (panel F21, five legs): a demoted verdict appends `halt_authority=suspended(F20-2026-09-02); no_sentinel; exit=advisory`, so a future reader is never left to infer a sentinel that was never written.

**What re-arms it — and the shortcut that does NOT.** An earlier draft of this paragraph said "K repeated fits of the recipe on one *frozen* store, separating seed scatter from store drift, with the band re-derived on that sd." **That measurement, executed as written, would recreate the bug this disarm just fixed.** A frozen store holds the DATA fixed, so those fits measure *seed scatter alone*; the scheduled gate samples seed scatter **plus** store drift, a new `data_end_date`, Boruta reselection and early stopping. The frozen-store sd is therefore strictly smaller than the operational one, and re-deriving a 4-sigma single-draw band on it re-arms the band **too tight** — the fictional-bar failure again, one calibration later, in the opposite direction. Which sd belongs to which statistic is the whole question, so both routes below name it:

| route | gated statistic | admissible denominator |
|---|---|---|
| **(A) preferred** | the **paired delta** `D = IC(fresh retrain) − IC(incumbent artifact)`, both scored on the **same current store** in one run | **K = 30** repeated fits on one frozen store. A shared store cancels store drift *by construction*, so D's residual dispersion IS seed scatter — the frozen-store number becomes the right denominator for *this* statistic, having been the wrong one for the absolute band |
| **(B) fallback** | the absolute single-draw IC, as gated today | the **across-draw sd of accumulated OPERATIONAL draws** (`HALT_ACTUATION_BASIS["all_operational_draws"]`, which `recorded_draws` feeds; n = 5 as of 2026-09-05 — `n_draws` is the live count — ≈ 9 after a year of quarterly firings, sooner off the weekly retrains). A frozen-store sd may be used only to decompose σ²_store = σ²_total − σ²_seed, never substituted |

`--use-existing` already produces route (A)'s incumbent term, and `docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md` is itself a paired-retrain design, so (A) is the shorter path as well as the sounder one.

*Why K = 30.* The relative standard error of a sample sd is `1/√(2(K−1))`; K = 30 gives 0.131, i.e. roughly ±25 % at 95 %. K = 10 is admissible **only** if the band is derived from the sd's upper 95 % bound (χ², df = 9: σ_upper ≈ 1.64 × the point estimate). K ≥ 8 is a seed-scatter *diagnostic* and never a band derivation. At a 10-minute fit K = 30 is ≈ 5 h; at the paired trial's observed ~38-minute median, ≈ 19 h — one overnight job either way.

The full condition is recorded machine-readably in `HALT_ACTUATION_BASIS["rearm_requires"]` beside the constants, with `rearm_k` and a `sd_to_statistic` map, and a unit test refuses any wording that a frozen-store-only measurement would satisfy. Until one of these routes is executed this gate is an alarm, not a control — the same standing this ADR gives the decay trigger below.

Tracked as **TODOS VS-20**, due **before the 2027-01-02 quarterly fire** (VS-15, the defect ticket that opened this, is closed by the change described here). VS-20 additionally requires a K-seed *deterministic* retrain mean rather than a single draw, a two-consecutive-draws rule for graded drift — the quarterly window refresh may dominate seed scatter, so √K shrinkage cannot be assumed — an interim review at the 2026-10-01 fire confirming the demotion behaved (row + page, no sentinel, exit 3), and recalibration of the weekly alert from *its own* metric's distribution rather than this one. The commit that flips `HALT_AUTHORITY` to `True` must cite the filed pre-registration's doc ID.

**The ADR-002 decay trigger is now DECOUPLED from this band.** §5.1's HALT and the "rolling Rank IC < 0.08 for two consecutive quarters" revisit trigger were literally the same number serving two purposes at two cadences with two consequences. The revalidation HALT is above; the strategic decay trigger remains **pending restatement on the artifact basis**, because it is a question about the deployed artifact's realized IC, whose dispersion has not been measured. It is advisory until then — an unmeasured null is not a control.

> ## ⚠️ READ THIS BEFORE THE REST OF THIS DOCUMENT
>
> **§1, §3, §4, §5 of this ADR are SUPERSEDED.** Only §2 (Equities v7 as
> canonical primary production) and the discipline patterns from §3 (weekly
> cadence, conviction composite, shadow portfolio, decision gate, run-stored
> artifacts, rate-of-change thesis) remain in force — and the discipline
> patterns have been restated verbatim in ADR-004 §3.
>
> - **ADR-004 (2026-05-09)** lifted §1's "research-only for non-equities" and
>   §4's "UW = confirmation only." All 7 domains may promote to live routing
>   per the per-domain ADR-004 §7 gate.
> - **ADR-005 (2026-05-10)** codifies the autonomous multi-domain learning
>   posture (auto-shadow-promotion, cross-domain reasoning routine, PPO + deep
>   hedger NN deferral). Read this for the current learning architecture.
> - **ADR-003 (2026-05-02)** added centrally-cleared futures as a parallel
>   production layer above the equity book.
>
> This ADR is preserved in-tree because the focusing decision it represents —
> retiring retail options trading on microstructure grounds, adopting the
> Festina discipline patterns — is load-bearing context. **Do not edit the
> Decision section below; write a new ADR instead.**

## Context

Sibyl is roughly 227K LOC across 713 Python, 174 OCaml, and 39 R files, with
seven domains (NFL, crypto, economics, MLB, NHL, weather, equities) plus a
prediction-market stack and a full options-pricing engine. That surface area
grew organically as each domain was added; it is not the product of a single
coherent thesis about where our edge actually lives.

As of 2026-04-18 the production-capable assets are:

- **Equities v7** — LightGBM LambdaRank cross-sectional ranker, Rank IC=0.139,
  IC IR=1.056, 97 features from a 497-feature pool, 252-day horizon, universe
  of 445 S&P 500 names plus 15 ADR large-caps. This is the only Sibyl
  artifact with convincing out-of-sample alpha.
- **OCaml DX engine** — BS / SVI / SABR / Heston / Rough Heston pricing, deep
  hedger (Bühler et al. 2019), Avellaneda-Stoikov market maker, full Greek
  stack, paper and live wiring to Deribit, Alpaca, Kalshi, Polymarket.
- **UW API** — 20 endpoints wired for dark-pool prints, options flow, analyst
  ratings, insider activity, institutional holdings.
- **Kalshi / prediction-market** infrastructure with seven domain plugins.

A strategic re-examination of the options book produced an uncomfortable
finding: retail options trading cannot produce legitimate risk-adjusted
returns at Sibyl's size. The structural costs — 50 to 300 bp round-trip
spreads, market-maker rebate advantage, co-location, IV skew already priced
by the MMs we are trading against — dominate whatever pricing edge a Heston
or Rough Heston model provides. Sophisticated pricing does not defeat
microstructure for a retail participant. Multi-model consultation (Gemini
2.5 Pro, GPT-5-mini, a local Qwen3-Thinking) reached the same conclusion
independently.

Separately, the user's brother John built a sibling system,
[Festina-Lente](https://github.com/jixo434/Festina-Lente), around a tight
discipline layer that Sibyl does not have:

- Weekly Tuesday cadence rather than continuous re-evaluation
- A conviction composite over six weighted signal sources (accumulation 0.37,
  dark pool 0.16, analyst 0.16, options flow 0.13, fundamentals 0.13, insider
  0.12) where every signal carries magnitude, time decay, and acceleration
- A mechanical shadow portfolio that measures execution alpha vs. the
  decisions that got logged
- An interactive HOLD / WATCH / TRIM / EXIT gate at each cadence
- A formal DECISIONS log that makes reversals explicit
- A run-stored pattern so every invocation leaves an audit trail
- A stated thesis that "rate of change is the thesis" — a signal is only
  useful if its derivative is known

Sibyl's strategies currently fire continuously and independently. The
discipline patterns above are the missing half of a trading system we
already have the quantitative half of.

## Decision

**1. Retire production options and prediction-market trading.** The OCaml
DX engine stays in the tree as a risk / Greeks library for equity-option
overlays on the Equities v7 book. It is not deleted, it is not archived to
a side repo — it remains importable, but no live strategy routes orders
through it in production mode. Kalshi and Polymarket client code likewise
remains in the tree as research substrate; `LiveTrader` in production mode
will not route orders to either venue.

**2. Equities v7 is the canonical production strategy.** Remaining model
work concentrates on extending horizon, deepening the fundamental feature
stack, and adding moat / quality / accruals composites. This is where
measurable alpha exists; this is where engineering time goes.

**3. Adopt a "Festina operating mode"** that implements the seven discipline
patterns from Festina-Lente as cleanroom Sibyl modules:

   - **Weekly cadence.** A `sibyl festina` CLI command runs on Tuesdays and
     produces the week's HOLD / WATCH / TRIM / EXIT recommendations.
   - **Conviction composite.** A weighted aggregator over accumulation,
     dark-pool, analyst, options-flow, fundamentals, and insider signals.
     Every signal carries magnitude, time decay, and acceleration — rate of
     change is first-class, not an afterthought.
   - **Shadow portfolio.** A mechanical book that tracks what the composite
     said to do, independent of what got actually executed, so execution
     alpha is measurable rather than asserted.
   - **Interactive decision gate.** Recommendations are not fills. A human
     accepts, defers, or overrides each one, and the choice is logged.
   - **Run-stored pattern.** Every invocation of the weekly job writes a
     full artifact — inputs, composite scores, recommendations, overrides —
     to durable storage. Implementation uses `FestinaRunRepository` (PG
     `festina_runs` table) plus `sibyl_events` (channel='festina',
     event_type='run_completed') rather than `AuditTrail`; the audit trail
     stays scoped to the 9 risk/order/settlement event types.
   - **Formal DECISIONS log.** This ADR directory continues that role.
     Material strategy shifts, like this one, land here.
   - **Rate of change is the thesis.** A signal without a known derivative
     is not actionable. Every feature in the composite must expose its
     velocity, not just its level.

**4. UW API is a confirmation layer, not a primary signal.** The twenty
wired endpoints tighten conviction on names that Equities v7 has already
surfaced. They do not by themselves originate positions.

**5. Portfolio shape is passive index core plus concentrated value
satellites.** The satellites come from Equities v7 conviction; the core
absorbs whatever the satellites do not explain.

**6. Credit Festina-Lente as inspiration.** The patterns above are adopted
as design patterns, implemented cleanroom in Sibyl — no code is copied.
The lineage is recorded here so it is not forgotten.

## Consequences

**Positive:**
- One coherent strategy instead of seven half-funded ones. Scarce
  engineering attention concentrates on verified alpha (Equities v7)
  instead of structurally-disadvantaged options trading.
- The discipline patterns reduce the whiplash that comes from strategies
  that fire continuously and independently. A weekly cadence with an
  explicit gate is easier to reason about, easier to audit, and easier
  to stop when it is wrong.
- The DECISIONS log (this directory) becomes load-bearing. Future pivots
  have to argue against a written record, not against a vibe.

**Negative:**
- Real engineering time went into the OCaml DX engine. That code keeps
  paying rent as a risk library, but the trading optionality it was
  built for is gone.
- The Kalshi paper-trading loop was producing useful feedback data
  (calibration, settlement flows, regime signals). Shutting down live
  routing reduces that signal, even though the infrastructure stays.
- If a genuine retail options opportunity does emerge — a new venue with
  inside-quote retail fills, for instance — we will be slower to pick it
  up because the muscle memory is no longer there.

**Neutral:**
- Prediction-market and options infrastructure stay in the codebase. They
  are no longer trading venues; they are research substrate and a risk
  library respectively. Deletion would be premature; promotion would be
  wrong.

## Verification

Concrete checks that this ADR is in force, not just written down:

```bash
# (a) The weekly entry point exists and runs:
uv run sibyl festina --help

# (b) The conviction composite module is present and configured:
uv run python -c "from sibyl.trading.festina import ConvictionComposite; \
                  print(ConvictionComposite.default_weights())"

# (c) LiveTrader enforces production-venue policy. Forbidden set is a class
#     attribute so the policy is declarative and inspectable without
#     constructing a trader (construction in live mode would raise).
uv run python -c "from sibyl.execution.live_trader import LiveTrader; \
                  assert 'kalshi' in LiveTrader._PRODUCTION_FORBIDDEN_VENUES; \
                  assert 'polymarket' in LiveTrader._PRODUCTION_FORBIDDEN_VENUES; \
                  assert 'deribit' in LiveTrader._PRODUCTION_FORBIDDEN_VENUES"

# (d) CLAUDE.md names the operating mode:
grep -q "Festina operating mode" CLAUDE.md
```

**Revisit trigger.** Reopen this decision if either:
- Equities v7 rolling Rank IC drops below 0.08 for two consecutive quarters
  (the alpha we pivoted toward has decayed), or
- Retail options microstructure changes materially — e.g. a new venue
  offers genuine inside-quote retail fills — making the structural
  argument against retail options trading no longer hold.
