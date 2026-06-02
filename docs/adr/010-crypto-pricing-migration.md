# ADR-010: Crypto Pricing Migration to the OCaml Kernel (Gated)

**Date:** 2026-05-30
**Status:** Proposed — **Blocker 1 CLEARED (2026-05-31); Phases 2-3 still gated.**
A closed-form BAW pricer now exists in OCaml (`ocaml/lib/pricing/american.ml`,
kernel method `price.american`), matching the Python `BAWPricer` to ~1e-14 under
the ADR-009 discipline (`american_reference.json` + `test_american_vectors.{ml,py}`).
Building it also surfaced — and fixed — a latent Python bug: `BAWPricer`'s
European leg (`_bs_call`/`_bs_delta`) ignored a per-call `r` override and used
`self._r`, so a per-call rate disagreed with the BAW parameters (~1% on
`r ≠ 0.05`; harmless on the production default path). The migration itself
(Phases 2-3 below) remains gated. Original text follows.

**Status (original):** Proposed — **gated, not started.** Documents the gate, the blockers,
and the validation contract that must pass *before* any migration line lands.
**Builds on:** ADR-007 (the kernel transport that makes OCaml pricers callable
from Python), ADR-009 (the differential-testing discipline this migration's
validation must follow), and ADR-007's scope fence (which explicitly deferred
this work to "its own ADR + back-compat validation").

## Context

Three Python modules under `src/sibyl/domains/crypto/` hand-roll option math that
OCaml does richer:

- `american_pricer.py` — Barone-Adesi & Whaley (1987) closed-form American
  approximation (`BAWPricer`), with `implied_probability(...)`.
- `options_implied.py` — `implied_prob(...)` and related option-implied features.
- `vol_surface.py` — a Python vol-surface fit (OCaml has Gatheral SVI + eSSVI +
  a Nelder-Mead fitter in `Sibyl_pricing.Vol_surface`, the crown-jewel exotics).

All three are imported by `src/sibyl/domains/crypto/model.py` — i.e. **their
outputs become features fed to the crypto XGBoost model (v16b, production).**

ADR-007 (A0) proved Python can call OCaml for a result; A1 (this batch) proved
the OCaml↔Python **European** BS agrees over a grid to the documented ~1e-6
precision (`tests/unit/trading/hedging/test_pricing_parity.py`). The obvious next
step is to replace the hand-rolled crypto pricers with kernel calls so there is
one pricing source of truth. This ADR exists to record **why that step is gated**
and what must be true to take it.

## The two blockers

### Blocker 1 — OCaml has no Barone-Adesi-Whaley American pricer — **CLEARED**

> **Resolved 2026-05-31.** `ocaml/lib/pricing/american.ml` is a line-for-line
> port of `BAWPricer.price_call` (kernel method `price.american`), matching the
> Python pricer to ~1e-14 (both use the erf-accurate `norm_cdf`). r≤0 (out of the
> BAW domain — the Python pricer raises `ZeroDivisionError` there) is guarded to
> return the European value. The original blocker text is preserved below.

`american_pricer.py` is a **closed-form** BAW approximation: European BS price +
an early-exercise premium with the critical price `S*` found by Newton-Raphson.
OCaml's only American support is `ocaml/lib/pricing/exotic.ml`'s `Anytime`
combinator — a **Monte-Carlo path** evaluation that takes the max discounted
payoff over exercise steps. That is a different method with different properties:

- It is **stochastic** (MC) where BAW is deterministic — feature values would
  jitter run-to-run unless seeded, and even seeded would not equal BAW.
- It is **orders of magnitude slower** than a closed form, on a path that
  currently computes a feature per contract per cycle.

So migrating `american_pricer.py` is not "call the kernel instead" — it requires
**first building a BAW (or equivalent closed-form American) pricer in OCaml**,
then validating it against the Python BAW under the ADR-009 discipline. Until that
OCaml pricer exists, this module cannot migrate. The early-close framing
(prediction-market contracts settling before expiry → functionally American) is
why BAW is used here in the first place, so dropping American semantics is not an
option.

### Blocker 2 — migration changes XGBoost feature inputs → requires a model soak

Even for the European pieces (`options_implied.implied_prob`, `vol_surface`),
swapping the Python implementation for the kernel changes the *numerical value* of
features feeding crypto v16b — by ~1e-6 in the clean case, more where the Python
and OCaml surface fits genuinely differ (different fitters, different objective).
A production XGBoost model trained on the Python-pricer features must not silently
start receiving kernel-pricer features at inference: that is train/serve skew. Any
migration therefore requires **retrain-on-new-features + a paper soak vs the
incumbent**, the same discipline as any feature change (cf. the equities v7/v8c
shadow-soak gate).

## Decision

**Do not migrate any crypto pricer until all of the following hold.** This ADR is
the gate; it ships with no code change beyond itself.

1. **European parity proven first (DONE for BS).** ADR-007/A1's
   `test_pricing_parity.py` establishes OCaml `price.bs` ↔ `bs.py` parity at the
   ADR-009 tolerance. Before migrating `options_implied`/`vol_surface`, extend the
   same runtime-parity harness to the *specific* kernel methods that would replace
   them (`iv.bs` and an SVI surface method), with golden vectors per ADR-009.

2. **American blocker resolved before `american_pricer.py` is touched.** Build a
   closed-form American pricer in OCaml (BAW or LSM-with-deterministic-controls)
   and validate it against the Python `BAWPricer` over a grid at an
   ADR-009-justified tolerance. No migration of this module before that pricer
   exists and its parity test is green.

3. **Feature-equivalence soak, not a cutover.** Migration lands behind a flag that
   lets crypto `model.py` compute features both ways and **log the divergence**
   for a soak window; only after the divergence is within the pre-registered
   tolerance on real data does the kernel path become the trained-on, served
   default. Retrain v16b's successor on the kernel-priced features and soak it vs
   v16b before any promotion — never hot-swap features under a frozen model.

4. **Fallback preserved (no-regression invariant, per ADR-007/008).** The Python
   pricers stay in the tree as the fallback when the kernel is unavailable; the
   migration makes the kernel the *preferred* path, not the *only* path. A dead
   kernel degrades to Python pricing, never crashes the crypto feature build.

## Consequences

**Positive**
- Records, before anyone writes migration code, that A3 is two real projects (an
  OCaml BAW pricer; a model soak), not a mechanical find-replace — preventing a
  well-meaning "just call the kernel" PR that would introduce train/serve skew or
  silently drop American semantics.
- Reuses ADR-009's discipline and ADR-007's fallback guarantee rather than
  inventing a one-off validation.

**Negative / watch-items**
- The duplication ADR-007 lamented (Python re-implementing OCaml pricing)
  **persists** in crypto until this gate is cleared. That is the accepted cost of
  not perturbing a production model's features.
- "Compute both ways and log divergence" doubles the crypto feature-pricing cost
  during the soak window. Bounded: it is a soak, not the steady state, and only
  on the crypto path.

## Verification (of the gate, not a migration)

```bash
# European BS parity (the prerequisite, shipped with this ADR's batch):
uv run pytest tests/unit/trading/hedging/test_pricing_parity.py -o "addopts=" -q
# Confirm the American blocker is real (OCaml has no closed-form American pricer):
grep -rniE "baw|barone|whaley" ocaml/lib/pricing/   # -> no closed-form American match
```

## Revisit triggers

- When an OCaml closed-form American pricer lands and passes ADR-009 parity vs
  `BAWPricer` → Blocker 1 clears; open the `american_pricer.py` migration step.
- When a crypto-v16b retrain is already scheduled for another reason → fold the
  kernel-priced-feature soak into that retrain rather than paying a standalone
  soak.
- When the crypto pricers are found to materially diverge from OCaml on live data
  (the A1 validation surfaces a real bug, not just a 1e-6 gap) → escalate; a *bug*
  in a production feature is a fix, not a gated migration.
