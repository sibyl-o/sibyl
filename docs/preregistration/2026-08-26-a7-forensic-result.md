# A7 composition forensic — RESULT

**Date:** 2026-08-26
**Stopping rule:** `2026-08-26-a7-forensic-stopping-rule.md`, committed
`02d3f726` at 2026-08-26T20:27:20-04:00 — **before** this forensic ran.
**Method:** read-only over `data/research/rsi_run4_a7/corpus_sealed.jsonl`
(11,520 rows). No re-derive, no re-split, no re-seal. CPU only, zero model spend.

---

## CLASSIFICATION: **F1 — tolerance mis-specification**

The `0.030` split-half tolerance was derived from item-level binomial
assumptions that this design does not satisfy. Given the design's own clustering,
the gate fails **~37% of the time on a corpus with no defect at all**. A7's
terminal verdict reflects the gate, not the corpus and not RSI.

## 1. The reported failure, reproduced exactly

    composition: a_null/ineligible split-half |0.068 - 0.108| > 0.030

Reproduced from the sealed rows: the statistic is `status ==
"ineligible_tail_floor"` within `stream == "a_null"` (n=3,840), split
**contiguously by `collection_index`** — i.e. acquisition order, not a random
split:

| split | first half | second half | d |
|---|---|---|---|
| `collection_index` (contiguous) | **0.1083** | **0.0682** | **0.0401** |
| `round < 3` vs `>= 3` | 0.1042 | 0.0724 | 0.0318 |

Overall a_null ineligible rate: 0.0883.

## 2. Why it is not a corpus defect

**The design is clustered, heavily.** `block_slots=20`, and slots within a block
share one world (stated in the A7 amendment itself):

    blocks (world_block_id) = 192      avg size = 20.0
    ICC = 0.6611                       design effect = 13.56

Effective sample size is therefore ~3,840 / 13.56 ≈ **283**, not 3,840.

**The same number under the two assumptions:**

| assumption | SE(diff) | observed 0.0401 |
|---|---|---|
| item-level i.i.d. | 0.00916 | **4.38 sigma** — overwhelming |
| cluster-aware | 0.03372 | **1.19 sigma** — ordinary |

**The honest null is a block-preserving permutation** (shuffle whole blocks
between halves; 4,000 draws, seed 20260828):

    median d = 0.0234     p95 = 0.0651
    P(d > 0.030 tolerance)  = 0.373
    P(d >= 0.0401 observed) = 0.252

The observed value sits at the **75th percentile** of its own null. A defensible
95% tolerance for this design is **~0.065**, more than double the 0.030 used.

## 2b. Which split the gate actually uses — verified, not assumed

This forensic originally described the split as "contiguous by
`collection_index`". The gate's code (`a7_sufficiency.py::check_a7_composition`)
in fact uses **even/odd `collection_index` parity**:

    even = corpus.composition_rates(stream, collection_parity=0)
    odd  = corpus.composition_rates(stream, collection_parity=1)

That distinction is load-bearing. A parity split that cut WITHIN blocks would
sample every block on both sides and largely CANCEL block effects — which would
invalidate the entire cluster argument below. Checked:

    PARITY split (the real gate): even=0.0682  odd=0.1083  d=0.0401
    CONTIGUOUS split (as tested): 0.1083       0.0682      d=0.0401
    blocks containing BOTH parities: 0 / 192

Every block's rows share one parity, so parity is a **block-level** split. Block
effects do not cancel, the cluster analysis applies exactly, and both splits
return identical numbers because both separate blocks. **F1 stands.**

Recorded because the original wording asserted a split mechanism without having
read the gate that implements it — the reproduction matched for a reason that
had not been checked.

## 3. The methodological trap this forensic nearly fell into

An **item-level** shuffle (which destroys the block structure) gives
`P(d > 0.030) = 0.002` and `P(d >= 0.0401) = 0.0000`. On that basis the correct
conclusion would have looked like F2 or F3 — go find the construction defect.

The **block-preserving** shuffle gives `0.373`. The two nulls disagree completely,
and the disagreement IS the finding. The analysis method required its own null
test before its output meant anything.

Recorded because the same shape caused the thing being diagnosed: a statistic
computed under an assumption the design never satisfied.

## 4. Corroborating detail

Per-round a_null ineligible rate swings far more than item-level sampling allows,
which is what an ICC of 0.66 looks like:

    round 0: 0.0953   round 1: 0.1250   round 2: 0.0922
    round 3: 0.0094   round 4: 0.1406   round 5: 0.0672

Round 3 (0.94%) and round 4 (14.06%) differ by ~15x between adjacent rounds. That
is world/block-level variation, not drift and not a defect.

The contiguous split direction (early 0.108 -> late 0.068) is consistent with
this: a contiguous cut in acquisition order groups whole blocks, so it inherits
block-level variance directly.

## 5. What this licenses, per the pre-registered rule

F1 licenses **a re-gate, not a new lineage**:

- Derive a cluster-aware tolerance from A7's **measured** variance components
  (ICC 0.66, design effect 13.6, block-preserving p95 ~0.065).
- Pre-register it.
- Re-run the SAME estimand on a **fresh held-out corpus** — the repair is tuned
  on A7 and therefore may not be validated on A7.
- **Does not consume** the one-further-lineage cap in §5 of the stopping rule.

## 6. What this does NOT establish

- It does **not** vindicate the RSI hypothesis. A7 still produced no information
  about the effect; it failed upstream of any effect estimate.
- It does **not** establish the endpoint is powerable. A6's terminal
  (`pass_fraction_endpoint_inviable_at_feasible_scale`) is untouched by this
  finding and remains the programme's only power evidence.
- It does **not** license A8 or any redesign of the estimand.

The honest summary: **one of the two terminals was an instrument artifact.** The
programme has one real power failure (A6), not two.

## 7. Open question for the re-gate

Whether a cluster-aware tolerance is *achievable at affordable n* is a separate
question from whether 0.030 was mis-specified. With design effect 13.6, tightening
the effective precision requires ~13.6x the items for the same item count, or
more blocks rather than more slots per block. That arithmetic should be done
BEFORE the re-gate lineage launches, not discovered at its cap — and if it shows
the required n is unaffordable, that is an F4/STOP outcome arriving by a
different route.
