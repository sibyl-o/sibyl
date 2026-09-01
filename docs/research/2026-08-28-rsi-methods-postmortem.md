# Six instrument failures in a pre-registered experiment

**RSI programme, runs A6–A7. Methods post-mortem, 2026-08-28.**
Shareable version: published artifact (see PR #1991).

A composition gate rejected a clean corpus 37% of the time and terminated an
experiment. Its three replacement thresholds were each unpassable by
construction. The test suite caught none of it.

---

## Summary

The experiment asked whether an LLM proposing density parameters improves when
fed feedback about its own prior attempts. Three streams × 20 slots × 192
world-blocks: `f` received an information-free sentinel, `a_own` its own
outcomes, `a_null` a donor's outcomes under permutation as an incoherence
canary. Primary estimand: the within-world contrast `a_own − a_null`.

Two terminals. **A6** was a genuine power failure — the endpoint could not be
estimated with usable precision at affordable scale. **A7** was a composition
gate firing, which a forensic later classified as an instrument artifact.

Two days of work repaired the gate, recovered most of the apparently-missing
data, and cut the bias bound by 4×. None of it changed the disposition,
**because every repair addressed bias and the binding terminal was variance.**

---

## The chain

Numbered because each failure created the conditions for the next.

### 1 — A split-half gate built on assumptions the design never satisfied

Tolerance `0.030`, derived from item-level binomial sampling. The design is
clustered (20 slots share a world) and the split fell on block boundaries, so
block effects did not cancel.

| assumption | SE(diff) | observed 0.0401 |
|---|---|---|
| item-level i.i.d. | 0.00916 | **4.38 σ** |
| cluster-aware | 0.03372 | 1.19 σ |

ICC 0.6611, design effect 13.56 — effective n falls from 3,840 to ~283. A
block-preserving permutation null puts the observed value at the **75th
percentile of its own null**, and the gate's false-failure rate on a clean
corpus at **37%**.

The trap: an item-level shuffle returns `p = 0.002` and points confidently at a
corpus defect that does not exist. *The analysis method needed its own null
test before its output meant anything.*

**Caught by:** forensic re-derivation.

### 2 — Three replacement thresholds, each unpassable

An equivalence test: the bootstrap interval must lie *inside* ±δ.

| signature | δ | B | half-width | P(pass) clean | status |
|---|---|---|---|---|---|
| first | 0.020 | 612 | 0.0200 | **0.1%** | voided |
| second | 0.040 | 192 | 0.0357 | **18.8%** | voided |
| third | 0.065 | 192 | 0.0357 | 89.3% | withdrawn (see 3) |

The first set half-width exactly equal to δ. The second left 0.0043 of slack
against SE 0.0182. A gate condemned for failing 37% of the time was replaced by
one that would fail 81%.

**Caught by:** adversarial review.

### 3 — A mechanism read off an identifier's name

The third margin survived only by excluding one sensitivity corner, on the
ground that `tail_floor` meant a score had hit a floor.

`tail_floor_violation` tests the challenger's tail *probability mass* against
the incumbent's, and the collector evaluates it **before `gate.score()` is ever
called**. There is no score. Nothing but the name suggested otherwise.

Two reviewers found the argument collapsing from the other side: under the
claimed mechanism the *optimistic* corner was equally false, so the registered
set used a mechanism to exclude one corner while keeping another the same
mechanism killed.

**Caught by:** reading the source.

### 4 — The bound was not the sharp one

Applying one imputation to *both* streams traces a diagonal through the
identified region; the sharp interval for a contrast takes opposite corners per
stream (`L_own − U_null`, `U_own − L_null`). Separately, 3.5–6.4% of slots were
unscored *without* being flagged ineligible — a mass comparable to the one being
measured, dropped from both numerator and denominator.

**Caught by:** adversarial review.

### 5 — A parser discarding four fifths of the proposals it rejected

`json.loads(text)` ran on the model's entire response. Prose alongside the JSON,
or a leading `+` on a number, failed the parse.

| class | count | share |
|---|---|---|
| range violations — correctly rejected | 7 | 1.4% |
| parse failures | 485 | 98.6% |
| … carrying a valid in-bounds proposal | **397** | **81.9%** |

Compounding defect: the error text is stored truncated to 120 characters, the
only reason the remainder cannot be recovered after the fact.

**Caught by:** reading the source.

### 6 — The missing data was not missing

Slots excluded before scoring still persisted the generative triple. Ladder
construction is a pure function of that triple plus a global geometry, and each
world is two deterministic hashes from a registered master seed.

| step | result |
|---|---|
| null test — recorded scores rebuilt from parameters alone | **15/15 bitwise under `==`** |
| positive control — eligibility re-fires on replayed rows | every sampled row |
| tail-floor slots recovered | 488/488 |
| parse-failure slots recovered | 397/397 |

The two recoveries behaved differently, and the data said so: **0 of 488**
eligibility-censored slots would have passed (that censoring selects narrow
densities, which score badly), while the parse-failure slots passed at roughly
the rates already observed — what a formatting failure should look like.

**This one worked, and generalises.**

---

## What the recovery bought

| stage | unobs a_own | unobs a_null | differential | width | separation |
|---|---|---|---|---|---|
| as sealed | 0.0751 | 0.1200 | **0.0449** | 0.19514 | +0.49074 |
| + eligibility replay | 0.0589 | 0.0638 | 0.0049 | 0.12266 | +0.49655 |
| + parse replay | **0.0190** | **0.0232** | 0.0042 | **0.04219** | +0.49585 |

The separation barely moves. The recoveries move the *bound*, not the estimate.

---

## Two conventions worth stating

### A materiality budget belongs to the variance, not the point estimate

| quantity | value | bound is |
|---|---|---|
| separation, world-bootstrap SE | 0.02905 | — |
| 0.5 × SE — conventional | 0.01452 | 2.9× over |
| 1% of the point estimate — declared | 0.00493 | 8.5× over |

The declared budget was 3× *tighter* than standard. The corpus fails either
way — but the rule is worth keeping explicit: **a declared threshold may be
replaced by a measurement-derived standard, never by a number chosen because
the data would clear it.** A 2% budget would have cleared. That is precisely
why 2% was not available.

### A refusal to answer can be an outcome, not a hole

| class | a_own | a_null | two-proportion z | reading |
|---|---|---|---|---|
| parse failure | 0.0503 | 0.0510 | −0.156 | symmetric — ignorable |
| abstention | 0.0005 | 0.0049 | **−3.715** | treatment effect |

The stream fed incoherent feedback declines ten times as often. Counting that
as censored data would have narrowed the canary's penalty — biasing the
contrast toward the hypothesis under test.

---

## What caught what

| # | failure | found by |
|---|---|---|
| 1 | gate tolerance mis-specified | forensic re-derivation |
| 2 | unpassable margins, twice signed | adversarial review |
| 3 | mechanism inferred from a name | reading the source |
| 4 | non-sharp identification bound | adversarial review |
| 5 | parser discarding valid proposals | reading the source |
| — | **caught by the test suite** | **none** |

Every failure was conceptual: a statistic computed under an assumption the
design did not satisfy, a threshold whose relationship to its own noise floor
was never checked, a mechanism taken on an identifier's authority. Tests
confirm code does what it was written to do. None of these were coding errors.

Mutation testing earned its place at a different job — verifying that new tests
failed for the reasons they claimed, catching four that passed for the wrong
reason. It validates tests; it does not supply the missing invariant.

> Why am I relying on adversarial review instead of automated invariants?

---

## Disposition: terminated

The binding constraint was never the composition gate. A6 terminated on a power
failure at the primary endpoint, and every repair since improves bias, not
variance. The identification work was sound and orthogonal to the thing that had
already ended the programme.

Two days of good work on the wrong axis is a recognisable failure mode: an
instrument problem is legible and tractable, a power problem is neither, and
attention flows to the tractable one. Noticing it requires someone to ask which
constraint actually binds.

**What survives:** the replay technique, which turns policy-excluded data back
into measurement wherever generative parameters and a deterministic seed are
persisted; the observed separation as exploratory evidence; and this account.

**Not authorised by this:** endpoint substitution. A continuous-margin endpoint
is a different programme and does not inherit the remaining lineage.
