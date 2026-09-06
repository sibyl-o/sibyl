# ADR-002: Festina Operating Discipline

**Date:** 2026-04-18
**Status: SUPERSEDED — read ADR-004 and ADR-005 first.**
**Amended by ADR-028 (2026-08-04):** the Equities v7 figures 0.139 / IR 1.056 cited in §2 and the §5.1 revisit bands (0.111 / 0.08) derived from them are on a RETIRED basis (v7 rebaselined 0.0474 / IR 1.331; gate bar 0.0563 / 1.88); restatement of the §5.1 bands is pending — see CLAUDE.md "Revisit triggers".
**Amended 2026-09-02 (panel F20, 7/7; operator-signed):** the §5.1 HALT band's sentinel authority is SUSPENDED — `equities_revalidate.HALT_AUTHORITY = False` (the band still classifies, persists and pages as WARN). VS-10's trial measured a single corrected-basis retrain draw at sd ≈ 0.03, so a healthy draw lands below 0.08 with p ≈ 0.85: the 2026-10-01 quarterly fire was a scheduled false halt. Authority returns only behind a pre-registered K-seed noise-aware floor (TODOS VS-20, due before the 2027-01 fire); `festina_ic_alert.sh` recalibrated to a collapse-only interim (−0.02) in the same change.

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
