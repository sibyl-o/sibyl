# ADR-017: Options Strategy Taxonomy — ADR-002 §1 Amendment

**Date:** 2026-06-14
**Status:** Proposed
**Amends:** ADR-002 §1 (the options-retirement half; the prediction-market half was already superseded by ADR-004). Does not touch ADR-002 §2/§3 (Equities v7 + Festina discipline), which remain in force.

> **One-line decision:** ADR-002 §1 retired *standalone retail options* on a microstructure argument that is about **paying** the spread/IV from a disadvantaged seat. That argument is correct and stays in force for *liquidity-paying* structures (market-making, naked long-vol into events). It does **not** govern structures where we *collect* the spread/premium (equity-option overlays — already carved out by §1) or where the edge is a documented risk premium with an offsetting leg (defined-risk relative-value vol). This ADR draws that line explicitly and opens a **paper-soak-gated** path for the latter.

## Context

ADR-002 §1 (2026-04-18) retired production options trading. Its argument: a retail
participant pays 50–300 bp round-trip spreads, faces the MM rebate/co-location
advantage, and trades against IV skew the MMs already priced — so sophisticated
pricing (Heston/Rough Heston) does not defeat microstructure. §1 explicitly kept
the OCaml DX engine "as a risk/Greeks library for **equity-option overlays** on
the Equities v7 book" — i.e. overlays were never retired; *standalone* taking was.

Two things have changed since 2026-04-18 that make a blanket "no standalone
options" over-broad:

1. **The engine grew a lot.** Full vol surfaces (SVI/eSSVI/SABR/Heston/Rough
   Heston), the complete Greek stack, the deep hedger, `greeks_stress` (IV-spike /
   smile-rotation / term-shift / corr-break), multi-leg net-Greeks limits, and the
   Intent-Ack execution contract all shipped. The 2026-04-18 blocker — *"can we
   even price and risk-manage this?"* — is no longer the binding constraint.
2. **Strategy modules already exist in-tree but benched:** `dispersion_strategy.ml`,
   `gamma_scalp_strategy.ml`, `earnings_straddle_strategy.ml`, `covered_call_strategy.ml`,
   `csp_strategy.ml`, `collar_strategy.ml`, `butterfly_strategy.ml`,
   `iron_condor_strategy.ml`, `calendar_spread_strategy.ml`. They are gated off the
   ADR-002 production allowlist and sit unused. Some are partial stubs.

The deep-dive that prompted this ADR (the earnings-straddle salvage, workflow
`wf_be4dc694-36a`) made the distinction sharp. A **long earnings straddle** is
§1's *worst* case — you take liquidity on **both** legs at the ask, into the single
most-arbitraged vol event, buying MM-inflated vol; you pay the spread twice on
entry. A **covered call on a HOLD** is the opposite — you **sell** premium you are
structurally positioned to sell. The same word "options" covers trades on opposite
sides of the microstructure tax. §1 lumped them; this ADR separates them.

## Decision

Classify every options structure by **which side of the spread/premium it sits on**
and **what its edge claim is**, and gate accordingly.

| Class | Examples | Side of the tax | Edge claim | Posture |
|---|---|---|---|---|
| **A. Market-making** | Avellaneda-Stoikov MM, Hawkes MM | Pay (lose the queue race) | Capture spread you cannot win as retail | **Retired** (ADR-002 §1, unchanged) |
| **B. Naked long-vol into events** | long earnings straddle/strangle | Pay twice, into MM-inflated event IV | Pricing beats the MMs (it does not, retail) | **Retired** — §1 in its strongest form; named explicitly so it is not re-litigated |
| **C. Equity-option overlays on the v7 book** | covered calls on HOLDs, cash-secured puts on WATCHes, collars | **Collect** premium; defined by an equity position we already hold/want | Harvest IV premium on names we have a fundamental view on | **Sanctioned** (already §1's carve-out) — soak each per ADR-005 asymmetry (paper→shadow autonomous, live needs sign-off) |
| **D. Defined-risk relative-value vol** | dispersion (index vs component), variance-risk-premium harvest, defined-width gamma scalp | Spread cost **offset** by a hedging leg; often net-short premium | A *documented structural risk premium* (correlation RP, VRP), not a beat-the-MM claim | **Gated** — admissible behind a paper-shadow soak + the full risk ladder; NOT auto-promoted; live routing needs operator sign-off |

**The principle:** §1's microstructure argument is an argument against *paying* the
spread/IV from a disadvantaged seat with a pricing-beats-MM thesis (classes A, B).
It is **not** an argument against *collecting* premium you are positioned to sell
(class C) or against capturing a *named risk premium* where an offsetting leg caps
the spread tax and the edge does not rest on out-pricing the MM (class D).

**Gating for classes C and D** (no new infrastructure — reuse what exists):
1. Runs in **paper only** behind `SIBYL_ADR002_OVERRIDE=<reason>` (or the existing
   `SIBYL_ADR002_SHADOW=true` for the covered-call shadow path) until it has a soak record.
2. Subject to the **full per-signal risk ladder** (KillSwitch → … → multi-leg
   net-Greeks → greeks_stress) — class D's correlated legs are exactly what the
   net-Greeks + scalar-bracket caps exist for.
3. **No auto-promotion to live.** ADR-005's PROMOTE asymmetry is preserved: a
   paper soak may auto-advance to shadow, but live capital routing requires explicit
   operator sign-off (`/promote_from_shadow` + the ADR-004 §7 criteria).
4. A soak is **data-gathering, not a promise to ship.** A soak that confirms the
   spread tax eats the edge retires the candidate — that is a successful soak.

**What this ADR does NOT do:** it does not re-enable classes A or B; it does not
route any live options order today; it does not weaken ADR-002 §2/§3 or ADR-005.

## Consequences

**Positive:**
- Unblocks the genuinely-different class C/D structures the grown engine can now
  price + hedge, without re-opening the class A/B trades §1 correctly killed.
- Turns benched, already-written strategy modules into soak candidates instead of
  dead code (or honest deletions if a soak fails).
- Replaces a blanket prohibition with a testable, side-of-the-tax criterion that
  future options proposals can be measured against.

**Negative:**
- Adds operating surface (paper soaks to monitor) at a time when focus is Equities
  v7. Mitigated: each candidate is opt-in behind an env override and off by default.
- Risk of "the soak feels free, so let's ship it" advocacy creep. Mitigated by (3):
  live routing still needs sign-off, and §1's inside-quote-retail-fills revisit
  trigger has **not** fired.

**Neutral:**
- Class A/B modules stay in-tree as research substrate (consistent with §1's
  "deletion would be premature").

## Verification

```bash
# (a) This ADR is indexed and classes A/B remain forbidden in production:
grep -q "017" docs/adr/README.md
uv run python -c "from sibyl.execution.live_trader import LiveTrader; \
  assert 'deribit' in LiveTrader._PRODUCTION_FORBIDDEN_VENUES"

# (b) Class C/D candidates run paper-only behind the override (no live route):
grep -rq "SIBYL_ADR002_OVERRIDE\|SIBYL_ADR002_SHADOW" ocaml/lib/trading/

# (c) The first concrete class-C deliverable (earnings overlay) is documented:
test -f docs/adr/018-volatility-strategy-suite.md
```

## Revisit trigger

- A class C/D soak produces a positive, spread-net edge over ≥1 quarter of paper →
  bring a specific `/promote_from_shadow` proposal under ADR-004 §7.
- A class C/D soak confirms the spread tax dominates → retire that candidate and
  record it here.
- ADR-002 §1's own trigger (a venue with genuine inside-quote retail fills) fires →
  reconsider classes A/B, which this ADR leaves retired.
