# Pre-registered stopping rule — A7 composition forensic

**Date:** 2026-08-26
**Status:** WRITTEN AND COMMITTED BEFORE THE FORENSIC RUNS. That ordering is the
point: a rule written after seeing the numbers is a rationalisation, not a rule.
**Applies to:** the read-only forensic of the sealed `rsi_run4_a7` calibration
corpus, and to what that forensic is permitted to license.
**Signed by:** operator (dro) — see sign-off line at the bottom.

---

## 0. Why this document exists before the forensic

A 7-leg panel consult (2026-08-26) returned unanimously that the correct next
action is a diagnosis, **not** a third amendment. Every leg independently named
the same failure mode, and one named it as already in progress:

> A6 terminal → write A7 to route around it → A7 terminal → (if you write A8 to
> route around it) → you are now running a programme about measurement design,
> not about RSI.

The specific trap they identified is **an amendment written without a diagnosed
cause for the previous terminal**, and its subtler cousin: a diagnosis that
quietly becomes amendment #3 because its findings were used to justify whatever
the operator already wanted to do.

This document removes that degree of freedom by deciding, in advance, what each
possible forensic outcome licenses.

## 1. What is NOT in question

The A7 verdict stands. It is sealed, machine-derived, and the protocol executed
as designed:

```
verdict: terminal          terminal_finding: terminal_non_powerable
volume:               ok   floors met
composition:          FAIL a_null/ineligible: split-half |0.068 - 0.108| > 0.030
instrument_constancy: ok   model_ids=['claude-sonnet-5'] shas=['bd64ff2564b5d0a1']
seal: 0b342b411e1e0a8d123e9618c7ef49490eaccc96ef60f947efa4883f99f61152
```

The forensic **may not** re-derive, re-split, re-label, re-seal, or otherwise
revise that verdict. It is a read-only autopsy whose only output is a
classification of *why* composition failed.

## 2. What the two terminals do and do not establish

Recorded here because the framing drives every subsequent decision, and because
my own initial reading of it was wrong.

**They do NOT establish that the RSI effect is too small.** A7 failed a validity
gate *upstream of any effect estimate* — composition is checked before the
hypothesis is tested. A7 therefore produced **zero information about the RSI
effect**. A6 is the only power evidence in the programme.

**They are not two independent signals.** A7 was written to route around A6, and
both rest on the same design family: rate-based quantities held to tight absolute
tolerances at affordable n. A shared design family sharing a failure mode is
common cause, not replication. Treating A6 + A7 as two independent votes is a
base-rate error.

## 3. The forensic: what it may look at

Read-only, CPU-only, zero model spend. In information-per-effort order:

1. **n per half, and the exact binomial SE of the difference.** 0.040 is roughly
   2σ at ~400 items/half and roughly 4.5σ at ~2,000/half. This one number may
   settle the question on its own.
2. **Per-block null rates, between-block variance, ICC.** Provenance records
   `block_slots=20`. If null rates vary by block, each half is effectively ~10
   block-level draws rather than thousands of i.i.d. items, and the 0.030
   tolerance rests on item-level binomial assumptions the design never satisfied.
3. **How the split was cut** — contiguous/generation-order vs seeded random, and
   whether it respects blocks.
4. **Permutation re-splits** — where 0.040 sits in the distribution of
   many random re-splits of the same sealed items.
5. **Provenance stratification** — batch, seed, template, timestamp, source;
   rates within and across strata.
6. **Reason-code breakdown** of `a_null/ineligible` — parse failure vs refusal vs
   truncation vs genuinely-not-a-testable-case.

## 4. THE STOPPING RULE

The forensic must terminate in exactly one of four classifications. Each
licenses one action and no other.

| # | Classification | What it means | LICENSES |
|---|---|---|---|
| **F1** | **Tolerance mis-specification** | Block/cluster structure (or an equivalent violated assumption) means 0.030 was never achievable at this n. Random re-splits routinely exceed it. | **A re-gate, not a new lineage.** Derive a cluster-aware tolerance from A7's *measured* variance components, pre-register it, and re-run the SAME estimand on a FRESH held-out corpus. Does not consume the amendment budget in §5. |
| **F2** | **Localised construction artifact** | A specific, independently testable defect (batch boundary, generator drift, unstratified draw, label bug) explains the gap and is fixable. | **One replication** of the SAME estimand with only that defect removed, on a fresh held-out corpus. Not an amendment — a bugfix re-run. |
| **F3** | **Real heterogeneity** | The corpus is a genuine mixture; standardising by strata removes the half effect, or per-item null rates are bimodal with no operational cause. | **Endpoint redesign required.** The estimand must no longer depend on a stable marginal null rate. This is a NEW PROGRAMME with its own pre-registration and its own cap — not A8. |
| **F4** | **Inconclusive** | No localised cause, no stable strata explanation, and the gap is not ordinary under random re-splitting. | **STOP.** See §6. |

**Binding constraint:** any repair identified by this forensic is tuned on the
A7 corpus and therefore may NOT be validated on it. Every licensed action above
runs on a fresh, held-out corpus.

## 5. Programme-level cap

Independent of the forensic outcome:

- **At most ONE further lineage** may be launched on the current claim family
  ("this system recursively self-improves on this task family") without a new
  programme-level pre-registration.
- If that lineage also returns terminal **for a powering/stability reason**, the
  programme concludes. No further amendment.
- An F1 re-gate or an F2 bugfix re-run does not consume this slot; an F3 redesign
  is a new programme and therefore does.

## 6. What STOP means, stated precisely

Stopping produces a **result**, not an abandonment. The honest sentence is:

> RSI was not demonstrable at this budget under the attempted operationalisations.

It is **not** "RSI is false", and it is **not** an open-ended promise of a future
amendment. The deliverable is the programme written up as a measurement-limit
finding, including an explicit upper bound on the detectable effect at this
budget, computed from A7's measured variance components.

If RSI remains the strategic goal after that, the next programme must seek a
**materially larger effect or a fundamentally different observable** — not a
fourth variation designed to survive the latest terminal criterion.

## 7. Treadmill self-check — to be answered honestly at each decision point

1. **Can I name a result that would make me stop?** If every conceivable terminal
   already has its next amendment envisioned, there is no exit condition and the
   programme is "keep amending until it passes".
2. **Knowledge audit.** After two lineages and ~11.5k calls: what do I now
   believe about RSI that I did not before? If the answer is "nothing, but I know
   a great deal about my corpus", that is calibration, not testing.
3. **Terminal-reason divergence.** A6 failed on endpoint viability, A7 on corpus
   composition — non-overlapping root causes. A third distinct root cause is
   strong evidence that no feasible measurement design exists at this budget.
4. **Metrology spend share.** If the majority of budget goes to validating the
   instrument rather than running confirmatory tests, the de facto goal has
   changed.
5. **The smoking gun:** an amendment written without a diagnosed cause for the
   previous terminal.

## 8. Sign-off

The forensic is authorised to run **after** this document is committed.

- Operator sign-off: **dro, 2026-08-26** (authorised: "draft the stopping rule
  then run the forensic")
- Commit containing this file is the pre-registration timestamp.
- Forensic results are recorded in a SEPARATE artifact and must cite which of
  F1–F4 they establish, with the evidence for that classification.
