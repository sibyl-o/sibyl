# Re-gate pre-registration — DRAFT, NOT YET SIGNABLE

**Date:** 2026-08-27
**Status:** DRAFT. Two inputs are missing (§6) and must be supplied before this
can be signed. It is deliberately published incomplete rather than with invented
numbers — a pre-registration whose tolerance was made up is the failure this
whole exercise exists to correct.
**Chain:** stopping rule `02d3f726` → forensic result `4e02f6fb` (classification
**F1**) → this document.
**Licensed by:** stopping-rule §4, F1 — "a re-gate, not a new lineage… does NOT
consume the one-further-lineage cap."

---

## 1. What is being changed, and what is not

**Not changed:** A7's TERMINAL verdict. It stands, sealed. This is not a
re-derivation.

**Changed:** the composition gate is **replaced**, not re-tuned. A 7-leg panel
consult (2026-08-27) returned unanimously that the split-half statistic is the
wrong *instrument* for a clustered design, not merely a mis-set threshold.

## 2. Why the split-half is dropped

It asks: *are two random halves of the corpus exchangeable?* Under block
randomisation that is **true by construction**, so the statistic measures the
allocation draw, not the corpus.

Measured on the sealed A7 corpus:

    ICC (world_block_id) = 0.6611     design effect at m=20 = 13.56
    block-preserving null: median 0.0234, p95 0.0651
    P(d > 0.030 tolerance) = 0.373    <- false-failure rate on a CLEAN corpus

A gate that fails 37% of the time on a defect-free corpus is not a gate.

It is also **blind to the failure mode that matters**: a corpus that is a 50/50
mixture of two world-generating processes, randomly allocated to halves, passes.
Homogeneity of random halves is not homogeneity of the world pool.

## 3. What the gate SHOULD have been watching

The primary endpoint is a **within-world contrast across streams**. Structure,
read from the sealed corpus:

    one world_block_id = 60 rows = 20 slots x 3 streams (f / a_own / a_null)
    `arm` is CONSTANT within a world (arms are BETWEEN-world)
    `cell_permutation` is a 20-element permutation

A marginal ineligible rate does not threaten a within-world contrast. **Differential**
ineligibility across streams does — it is censoring on the very axis the primary
differences over. Measured:

    f       83/3840 = 0.0216
    a_own   66/3840 = 0.0172
    a_null 339/3840 = 0.0883      <- 4-5x the other two

**No gate was watching this.** It may be correct by construction (a_null is the
null condition and may legitimately floor more often) — but that is precisely
the question a composition gate should answer, and the old instrument could not
see it. See §6.1.

## 4. The replacement checks

All three are cluster-aware by construction and computable at current cost. Each
is tied to a named failure mode; a check with no failure mode it can detect does
not belong in a gate.

### G1 — Cross-stream differential ineligibility (within world)

**Detects:** differential censoring across the contrast axis — the only
composition property that can bias the primary result.

**Statistic:** per-world ineligible-rate differences between streams, paired
within `world_block_id`; cluster-robust CI over the B worlds (world-level
bootstrap, resampling whole worlds).

**Why it is immune to the defect that killed A7:** it rides the same within-world
pairing as the primary, so between-world variance cancels rather than dominating.

**Margin:** REQUIRED INPUT — see §6.1. Pre-registered as an EQUIVALENCE test:
the cluster-robust CI for the stream difference must lie inside ±δ, where δ is
the largest differential censoring that leaves the primary conclusion unchanged.

### G2 — Location check on the ineligible rate

**Detects:** the generator running off-spec (config/prompt/model change).

**Statistic:** |p̂ − p₀| with a world-level bootstrap CI. Uses the whole corpus
once rather than differencing two noisy halves, which is why its SD is about
half the split-half's.

    as-built precision: SE = sqrt(p(1-p)*deff/n) = 0.0169  ->  95% band ±0.033
    to reach ±0.030: approximately +21% calls  (NOT the 5x a split-half needs)

**Margin:** REQUIRED INPUT — see §6.2.

### G3 — Structural audits (deterministic, free)

**Detects:** pairing corruption, world reuse, allocation bugs.

- `fed_history_hash` chains intact; `donor_index` alignment consistent
- no `world_block_id` reused across rounds; no duplicate worlds
- every world carries all 3 streams and a complete 20-slot permutation
- world-count floor: B ≥ B_min (§6.2)

These are exact, cost nothing, and would have caught construction defects the
split-half could not.

## 5. Design change: more WORLDS, not more slots

Measured from the sealed corpus — the within-world contrast (a_own − a_null),
decomposed:

    worlds with both streams: 185
    observed var(tau) = 0.006421     sampling noise = 0.000220
    sigma^2_tau (real between-world effect heterogeneity) = 0.006201  (96.6%)

Because `Var(contrast) ≈ σ²_τ/B + σ²_w/(B·m)` and σ²_τ dominates, **B is the
binding constraint for the PRIMARY endpoint too** — additional slots per world
barely help either endpoint.

This dissolves the apparent gate-vs-primary conflict: both want more worlds.

**But m may be structural.** `cell_permutation` is a 20-element permutation, so
reducing m likely breaks the design. Therefore the pre-registered direction is
**hold m at whatever the primary structurally requires and increase B**, not
"reduce m to make the gate cheap". If an audit of the primary contrast shows the
20 slots are exchangeable replicates rather than a required permutation, reducing
m becomes available and is strictly better — but that audit must come first
(§6.3).

## 6. REQUIRED INPUTS — this document cannot be signed without them

### 6.1 The equivalence margin δ for G1

Derived from a sensitivity analysis: how much differential ineligibility across
streams changes the primary conclusion? δ is the largest value that leaves it
unchanged.

**This must be computed, not chosen.** And the existing 4-5x gap
(a_null 0.0883 vs a_own 0.0172) must be explained from the design rationale
BEFORE the re-gate runs. If it is by construction, say so and δ applies to
deviations from the expected pattern. If it is not, that gap is itself a finding
and the re-gate is premature.

### 6.2 The band for G2, and B_min

Same principle: the largest |p̂ − p₀| that leaves calibration bias negligible.
The original ±0.030 may or may not be that number — it was inherited from the
failed gate and its provenance is not recorded. **Do not carry it forward by
default.** If ±0.030 has a downstream justification, restate it; if it was
arbitrary, re-derive it.

### 6.3 Minimum structural slots-per-block

Does the primary contrast require all 20 slots (permutation), or are they
exchangeable replicates? Answerable from the frozen design and the primary
contrast matrix, without new calls.

## 7. Guard against "tuning until it passes"

The discriminator, stated in advance: tuning would be *observing d = 0.0401 and
setting the tolerance to 0.041*. That is not what is happening here —

- the instrument change was licensed by a forensic classification (F1) recorded
  **before** the numbers were interpreted, under a stopping rule committed before
  the forensic ran;
- a test with a 37% false-failure rate is being corrected, which is **size
  restoration** — the opposite direction from p-hacking;
- every margin in §6 must be derived from downstream sensitivity, never from
  what the observed data would clear;
- A7's ICC and σ²_τ are used as **planning** inputs only. Critical values are
  frozen before the new corpus is generated, and the decision uses only the new
  corpus.

**Binding:** every repair here is tuned on A7 and therefore may NOT be validated
on A7. The re-gate runs on a fresh, held-out corpus.

## 8. Cap accounting

Per stopping-rule §5: an F1 re-gate **does not consume** the one-further-lineage
cap. If this re-gate itself terminals for a powering/stability reason, the
programme concludes — that consumption is not deferred a second time.

## 9. Sign-off

**NOT SIGNED.** Blocked on §6.1, §6.2, §6.3.

- Operator sign-off: _pending_
- Commit of the completed version is the pre-registration timestamp; this draft
  is not a pre-registration.
