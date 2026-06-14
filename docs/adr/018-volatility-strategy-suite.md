# ADR-018: Volatility Strategy Suite

**Date:** 2026-06-14
**Status:** Proposed
**Depends on:** ADR-017 (options strategy taxonomy). Inherits ADR-005's PROMOTE asymmetry and ADR-004 §7's live-routing gate.

> **One-line decision:** Enumerate the volatility/options strategies worth soaking
> under ADR-017's class C (overlays) and class D (defined-risk relative-value), in
> priority order, each backed by a research-registry entry and (mostly) an existing
> OCaml module. The **earnings-aware overlay** ships first because it is class C
> (sanctioned, no override) and rescues already-built substrate. Everything else is
> class D, paper-soak-gated, off by default.

## Context

ADR-017 opened a gated path for collect-premium overlays (class C) and defined-risk
relative-value vol (class D). The research registry (`research/categories/options.json`,
`microstructure.json`, `execution.json`) already curates the literature for a coherent
suite, and several modules exist in-tree but benched (`dispersion_strategy.ml`,
`gamma_scalp_strategy.ml`, the `VRPHarvestStrategy` Python strategy, plus the
overlay modules `covered_call_strategy.ml` / `csp_strategy.ml`). This ADR records
which candidates we intend to soak, why, and in what order — so the suite is a
deliberate roadmap, not opportunistic one-offs.

The engine already provides the primitives (SVI/eSSVI/SABR/Heston surfaces, full
Greeks, deep hedger, `greeks_stress`, multi-leg net-Greeks limits), so each
candidate is a *wiring + soak* exercise, not a from-scratch build.

## Decision

Pursue the following, in priority order. Each is gated per ADR-017 (paper soak →
shadow autonomous → live only on operator sign-off). None routes live capital on
acceptance of this ADR.

### P1 — Earnings-aware overlay (ADR-017 class C, sanctioned) — SHIP FIRST
Reframe the (benched, stub) standalone `earnings_straddle_strategy.ml` into an
*overlay filter* on the sanctioned short-premium books, salvaging its genuinely-built
substrate (earnings-calendar pipeline + ATM-straddle implied-move pricing):
- **covered_call:** do not write a call across an earnings date on a HOLD name
  (assignment-into-a-gap risk) — directly serves the `assignment_rate < 25%`
  covered-call soak gate.
- **csp:** use earnings proximity + the implied-move estimate to skip or widen the
  put-write premium threshold near earnings.
- **Prerequisite:** the earnings feed is currently dead (`scripts/earnings_calendar_service.py`
  FMP endpoint 403s → permanently empty calendar → every downstream is a no-op).
  Repoint to Finnhub / AlphaVantage (both live as MCP tools); keep it fail-closed
  (empty calendar ⇒ no action). This is class C → **no `SIBYL_ADR002_OVERRIDE` needed.**
- The standalone long straddle stays **retired** (ADR-017 class B). A paper soak of it
  behind `OVERRIDE` is permissible *only* as §1-empirical data and *only* after its
  missing exit is implemented — never as a promotion path.

### P2 — Variance Risk Premium harvest (ADR-017 class D)
Systematic net-short-vol harvest of the documented VRP (registry: "Expected Stock
Returns and Variance Risk Premia"). VRP is already a Festina *proxy*; harvest it
directly via defined-risk structures. `VRPHarvestStrategy` exists (Python) — port/wire
to the engine's surfaces, soak behind override. Net-short premium ⇒ on the right side
of the IV tax; the risk is tail/crash, which is exactly what `greeks_stress` + the
deep hedger gate.

### P3 — Dispersion (ADR-017 class D)
Index vol vs single-stock vol on rich/cheap implied correlation (registry:
"Correlation Risk Premium and Dispersion Trading"). `dispersion_strategy.ml` exists.
The offsetting index/component legs cap the spread tax; the multi-leg net-Greeks +
scalar-bracket caps are the load-bearing risk control. Soak behind override.

### P4 — Defined-width gamma scalp (ADR-017 class D)
`gamma_scalp_strategy.ml` exists; the "Expiry Gamma Position Scaler" registry item is
the reference. Defined-width (not naked) so the spread tax is bounded. Lower priority —
gamma scalping is the most execution-sensitive (frequent re-hedging) and most likely to
have the edge eaten by retail spreads; soak with that hypothesis explicit.

### Signal-only (not standalone strategies)
- **IV-skew / term-structure predictors** (registry: "Implied Volatility Skew as
  Return Predictor", "Leverage Effect") → feed the equities overlay + Festina
  conviction, not a standalone book.
- **Exotic combinator DSL** (registry: "Exotic Option Framework — Contract
  Combinators DSL") → infrastructure/research; OCaml-native; not a near-term soak.

## Consequences

**Positive:** a deliberate, research-anchored vol roadmap that reuses existing modules
+ engine primitives; P1 turns benched stub plumbing into rent-paying sanctioned infra.

**Negative:** N paper soaks to monitor. Mitigated: strictly ordered, each off by
default behind an env override, advanced only on a positive soak.

**Neutral:** acceptance commits to *soaking*, not shipping. A failed soak retires the
candidate and is recorded here (mirrors ADR-002's "promotion would be wrong" posture
until evidence exists).

## Verification

```bash
grep -q "018" docs/adr/README.md
# P1 substrate present + feed fix landed (no longer the dead FMP endpoint):
test -f scripts/earnings_calendar_service.py
ls ocaml/lib/trading/{dispersion,gamma_scalp,covered_call,csp}_strategy.ml
```

## Revisit trigger

- Any candidate's paper soak crosses its acceptance bar → specific
  `/promote_from_shadow` proposal under ADR-004 §7.
- Equities v7 rolling Rank IC < 0.08 for two quarters (ADR-002's trigger) → pause the
  suite; the core alpha thesis takes priority over overlays.
