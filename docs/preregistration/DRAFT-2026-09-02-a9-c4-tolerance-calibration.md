# A9 — Criteria-Lane Amendment: C4 split-half tolerance calibration (DRAFT v2)

> ⚠️ **SUPERSEDED — operator adjudication, 2026-09-05: "#2093 stands, supersede
> #2087."** This document was a parallel session's registration of the same A9
> amendment slot, operator-signed 2026-09-02 4 min 31 s after the operative
> document (both signatures effected at merge: #2093 merged 18:20:13Z; this
> one, #2087, merged 18:24:44Z; neither session could see the other). Both
> signatures were real
> operator acts — the adjudication resolves the collision, not the provenance.
> The OPERATIVE A9 registration is
> `docs/preregistration/2026-09-02-a9-composition-tolerance-calibration.md`
> (#2093): its τ is the §3.1 one-sided 90% upper bound (empirical 90th
> percentile) on the family-wise `d_max`; this document's nearest-rank p95
> was never the bound the merged C4 driver implements, no calibration ran
> under either document, and this file licenses no A9 action. The merged C4
> driver (#2097) binds the operative document exclusively (`PREREG_REL`, the
> §9-marker precondition, and the manifest's `prereg_sha256`). Kept for
> provenance — a signed document is never deleted; never cite this file as the
> A9 registration. Note the "F17" panel record this document cites
> (`vs4_vs11_panel_F17_raw.md`) is a distinct panel run from the operative
> document's F17/F18 rounds — a naming collision; both records stand.

**Status: SIGNED — operator, 2026-09-02 (panel-reviewed F17, 7 legs; v2 is the
adjudicated response). ⚠️ Quantile RESOLVED at sign-off: τ = the nearest-rank
p95 of the familywise null, per this document's recommendation — the memo's
"90% one-sided" sketch is superseded by the forensic's own p95 arithmetic; no
distribution has been observed. Zero collection calls — synthetic or real —
until the REMAINING §5 steps (freeze record → affordability-at-anchor →
calibration) complete in order.** v2
incorporates the 7-leg panel review of 2026-09-02 (raw legs
`.claude/handoff/2026-09-02/vs4_vs11_panel_F17_raw.md`); the one genuine
operator decision it surfaced is marked ⚠️ in §2.
**Numbering:** the adjudication memo (PR #2067, `docs/adjudications/RSI-A7/974ba33f.md`)
proposed "A8"; the operator note renumbers it **A9** — A8 is taken by the voided
re-gate campaign (disqualified on identification, bound 44.84x).

---

## 1. The measured failure this amendment repairs

A7 terminated 2026-08-26 on the composition criterion:

```
composition: a_null/ineligible split-half |0.068 - 0.108| > 0.030
```

The forensic (`docs/preregistration/2026-08-26-a7-forensic-result.md`) classified
it **F1 — tolerance mis-specification**: the `0.030` was derived from item-level
binomial arithmetic, but items cluster by day-block (measured ICC **0.66**,
design effect **13.6**); under the null the block-preserving split-half
difference has median 0.0234, **p95 = 0.0651**, and the frozen check's null
false-fire probability was **P(d > 0.030) = 0.373**. The stopping rule's F1 row
(quoted verbatim, `2026-08-26-a7-forensic-stopping-rule.md` §4): *"A re-gate,
not a new lineage. Derive a cluster-aware tolerance from A7's **measured**
variance components, pre-register it, and re-run the SAME estimand on a FRESH
held-out corpus. Does not consume the amendment budget in §5."* Whether a
tolerance derived on a fresh pipeline-null corpus (rather than on A7's own rows)
satisfies "from measured variance components" is ratified — or not — by the
sign-off panel in §5, not assumed here.

## 2. The C4 calibration study (adopted option-1, operator 2026-09-01)

**Estimand:** the null sampling distribution of the composition check's OWN
trigger statistic at the frozen A7 block/round geometry — and because
`composition_band_pp` is applied by `check_a7_composition` across every
composition class × stream it evaluates, the calibrated quantity is the
**FAMILYWISE** null: τ such that P(ANY evaluated cell's split-half |difference|
exceeds τ) equals the chosen size under the null. Calibrating only the one cell
that happened to fire (a_null) would leave every sibling cell's false-fire rate
uncontrolled (panel: OpenAI, blocker).

* **Corpus:** fresh **synthetic / pipeline-null**, generated under the frozen A7
  channel and world cadence — the same collector, slot ledger, block worlds and
  record shapes, with the LLM leg replaced by the pipeline-null generator.
  **Zero real-LLM calls.**
* **Statistic binding:** the exact frozen implementation —
  `sibyl.research.rsi_experiment.a7_sufficiency.check_a7_composition` and its
  transitive closure (`a7_corpus`, `corpus_sufficiency`, constants loaders) —
  invoked through the real entry point, with the module sha256s recorded in the
  §5 freeze record and asserted at startup (the `rsi_derive_criteria_a7.py`
  freeze-contract pattern). "Same code path" alone is not binding (6 legs).
* **Split/replicate algorithm, frozen here, not at run time:** each replicate
  resamples whole day-blocks with replacement at the frozen block count; the
  even/odd `collection_parity` split is formed exactly as the frozen check forms
  it; the quantile estimator is **nearest-rank (inverse-CDF, no interpolation)**;
  a degenerate replicate (an empty half for any evaluated cell) is COUNTED and
  reported, never silently redrawn — > 1% degenerate replicates invalidates the
  run as a generator-fidelity failure. **≥ 10,000 replicates**, or enough that
  the Monte-Carlo SE of the target quantile is < 0.002, whichever is larger.
* **Seeds:** BOTH the generation PRNG seed and the bootstrap seed are frozen at
  sign-off (an unfrozen generation seed is a reroll-until-favorable channel —
  Gemini, blocker). One generation, one derivation; a re-run of either requires
  a dated amendment and a new seed, and the first result stays recorded.
* ⚠️ **OPERATOR DECISION — the size of the tolerance.** The adjudication memo's
  option-1 sketch said "90% one-sided upper bound"; the forensic's own corrected
  arithmetic is the **95th percentile** (p95 = 0.0651 on A7's rows). These are
  different false-fire budgets (10% vs 5% per application of the familywise
  check) and all seven panel legs flagged the discrepancy. **Recommended: τ =
  the nearest-rank p95 of the familywise null**, matching the forensic's framing
  and the original check's evident intent; choosing 90% instead is legitimate
  ONLY as a deliberate, stated preference for catching instrument drift at the
  cost of doubled null false-fires — the number must be picked HERE, at
  sign-off, and never after the distribution is seen.
* **Anchor + frozen acceptance band:** the forensic's block-preserving p95 on
  A7's own corpus is **0.0651** (exact, not "~0.065"). If the C4 familywise τ
  at the SAME quantile lands outside **[0.7 × 0.0651, 1.4 × 0.0651] =
  [0.0456, 0.0911]**, the calibration is INVALID as a generator-fidelity
  finding: the single failure route is a generator investigation recorded as
  its own artifact; any regeneration is a dated amendment with a new seed; no
  "iterate until sane" (4 legs). Inside the band, τ binds as derived — in
  either direction.

**Identification firewall, stated as an enumeration** (the absolute form
contradicted itself — the anchor IS run-4-derived; Kimi, blocker): the ONLY
A7/run-4-derived quantities that enter this study are {ICC 0.66, design effect
13.6, the block/round geometry, the 0.0651 anchor}, all published in the
forensic, used ONLY for §4 planning and the §2 acceptance band — never as τ,
never as a generator parameter, never in the bootstrap. No other run-4 quantity
— rates, marginals, per-block values, the corpus file — is an input to
generation, derivation, or acceptance. Nothing the operator has seen selects τ.

## 3. What this amendment binds — and what it does not

* The derived τ replaces `composition_band_pp` **only in the A9 constants table**
  frozen at the re-gate's own pre-registration; `a6_constants`/`a7_constants`
  are history and are never edited.
* The re-gate re-runs the **SAME estimand** on a **FRESH held-out pipeline
  corpus** — disjoint from A7's rows AND from the C4 calibration corpus (the
  repair may not be validated on the data that tuned it). It inherits
  one-look-final and earliest-breach-renders unchanged.
* It does **not** consume the stopping rule's §5 lineage cap (per the F1 row
  quoted in §1, subject to the §5 ratification noted there); no A7 re-analysis;
  no mixing of C4 rows with A7 rows anywhere.
* It does **not** vindicate the RSI hypothesis, un-terminate A6's power verdict
  (the programme's only power evidence), or license any estimand redesign.
* A successful calibration is evidence about the INSTRUMENT's null, not about
  pipeline fidelity or the hypothesis.

## 4. Affordability arithmetic — de-circularized, run BEFORE the calibration

The §-order is: sign-off → freeze record → **affordability at the ANCHOR**
(0.0651, with sensitivity over the §2 band edges) → calibration → affordability
RE-CHECKED at the derived τ → re-gate pre-registration. The pre-calibration
artifact must state, numerically: the day-block count (not item count) required
for the frozen check to bind at each band edge given the re-gate's planned
collection size; the implied wall-clock and call budget under the frozen
cadence; and hard caps (calls, hours, dollars) that the re-gate may not exceed.
**DE 13.6 is a PLANNING estimate from A7** — the calibration re-estimates
ICC/DE on the synthetic corpus, and a re-estimate differing by more than 30%
re-opens this section before any re-gate filing. **If the verdict is
unaffordable at the derived τ, that is an F4/STOP arriving by a different route
(forensic §7): recorded as such, no re-gate pre-registration, no collection.**

## 5. Process to activation (nothing runs until all six, in order)

1. 7-leg panel review — DONE 2026-09-02 (this v2 is the response; raw legs in
   the handoff dir);
2. operator sign-off with a dated note in this file, resolving the ⚠️ quantile
   decision (DRAFT → signed) — **DONE 2026-09-02: signed, τ quantile = p95 as
   recommended**;
3. freeze record BEFORE any replicate: sha256 of the generator, the derivation
   driver, `a7_sufficiency` + its transitive closure, the constants tables, the
   two seeds, the replicate count, the quantile estimator, the band, and the
   interpreter/RNG-implementation versions;
4. the §4 affordability-at-anchor artifact — **unaffordable at every band edge
   stops here**;
5. the calibration run (synthetic only) + the §4 re-check at derived τ;
6. the re-gate's OWN pre-registration citing τ and this amendment — collection
   starts only under THAT document, never under this one.

---

*Draft v2, 2026-09-02 (VS-4). Anchors: adjudication memo 974ba33f (option-1 +
renumber note); forensic result + stopping rule (2026-08-26); panel F17 raw legs
(7/7 on the quantile inconsistency; 6/7 on hash-freezing the statistic; 4+ on
the acceptance band and de-circularized affordability).*
