# A9 — Calibration study C4: the composition split-half tolerance, re-derived on a fresh pipeline-null corpus

**Status: REGISTERED — operator-signed (§9), in force at the merge of
PR #2093.** The §9 decisions were recorded 2026-09-02 and the signature
is effected by the operator-authorized merge, per the merge-as-signature
convention established by amendment PR #2085. This document was the
drafting deliverable of TODOS **VS-4**, which completed at that
signature. No constant changes under this document (§7.2: only A10, on
its own signature, may move `composition_band_pp`).

**Lane:** INSTRUMENT (one frozen constant, `composition_band_pp`). A9
changes **no** estimand, **no** endpoint, **no** channel, **no** world
cadence, and **no** collection geometry. It calibrates one tolerance and
measures the operating characteristics of the check that tolerance
parameterizes.

**Applies to:** a fresh, synthetic, zero-LLM calibration corpus family
(C4). The sealed run-4 corpus
(`data/research/rsi_run4_a7/corpus_sealed.jsonl`, seal
`0b342b41…`) is **never an input**, is not re-read, is not re-scored, and
is not pooled. Its TERMINAL verdict stands, sealed and unaltered.

---

## §0 What this document is, and what it is not

| | |
|---|---|
| **Is** | A pre-registration for a compute-only calibration study (C4) that derives a value for the frozen constant `A7_CONSTANTS["composition_band_pp"]` and measures the realized false-fire and detection power of the check that constant gates. |
| **Is not** | A licence to collect. A licence to re-open A7. A re-derivation of run 4. A claim about the RSI hypothesis. A repair of the A6 terminal. |
| **Produces** | Either a derived τ **plus** a measured operating characteristic, or a pre-declared refusal. Both are outcomes of record. |
| **Costs** | Zero real-LLM calls. CPU only, on gmk. |

---

## §1 Trigger and provenance (disclosed in full)

### 1.1 The measured failure

Run 4 of the A7 lineage (`rsi_run4_a7`) returned
`terminal_non_powerable` at the 6-round cap on the `composition` check:

```
composition: a_null/ineligible split-half |0.068 - 0.108| > 0.030
expected_rounds = 6   extension_reasons = []
checks: volume=1  composition=0  instrument_constancy=1
certificate = null    criteria = null
```

The fired criterion is `DRAFT-2026-08-21-instrument-lane-amendment-a7.md`
**§2.7**, "Cap exhaustion named (v2.1, Kimi)": *if any precondition
(n_ref, block minima, composition floors) is still unmet at the 6-round
cap, the outcome is TERMINAL_NON_POWERABLE — no seal, no discretion.*
Zero observations of the primary endpoint (§2.8) exist; the derivation
never reached `derive_bar`.

### 1.2 The F1 forensic

`docs/preregistration/2026-08-26-a7-forensic-result.md` (read-only over
the sealed rows; committed stopping rule `02d3f726`, filed before the
forensic ran) classified the failure **F1 — tolerance
mis-specification**, and published:

```
ICC (world_block_id) = 0.6611        design effect at m=20 = 13.56
SE(diff), item-level i.i.d.          0.00916   ->  observed d = 4.38 sigma
SE(diff), cluster-aware              0.03372   ->  observed d = 1.19 sigma
block-preserving permutation null    median 0.0234   p95 0.0651
P(d > 0.030) under that null         0.373
P(d >= 0.0401 observed)              0.252
```

The forensic also verified (§2b) that the gate's split is **even/odd
`collection_index` parity**, not the contiguous split its first draft
asserted — and that **0 of 192 blocks contain both parities**, so parity
is a *block-level* split and the cluster argument applies exactly.

`τ = 0.030` is `composition_band_pp = 3.0`, a **carried A6 value** in
`src/sibyl/research/rsi_experiment/a7_constants.py`. It was derived under
item-level binomial assumptions the design does not satisfy.

### 1.3 The adjudication

First Verdict-Shepherd adjudication, memo
`docs/adjudications/RSI-A7/974ba33f.md`, merged as
**PR #2067** ("[draft] RSI-A7 adjudication — TERMINAL (974ba33f)",
merged 2026-09-01T13:09:00Z). Ledger row appended to
`data/verdict_ledger/adjudications.log` (gmk, gitignored) with:

```
run: rsi_run4_a7        kind: derivation_report
content_sha256: 3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a
decision: adopt         chosen_option: option-1
decided_at: 2026-09-01T12:58:00Z
```

**Operator note, verbatim:** *"Adopting the C4 tolerance calibration — the
forensic's F1 remedy (tau=0.030 mis-specified, 37% null false-fire,
correct ~0.065) executed the identification-safe way the A8 DQ demands
(fresh pipeline-null corpus, nothing operator-seen); renumber the proposed
amendment A9 — A8 is taken by the voided re-gate lineage."*

**Renumber recorded:** the memo's three options each proposed an
amendment numbered "A8". A8 is taken by
`docs/preregistration/2026-08-27-a8-regate-preregistration.md` (signature
voided twice, campaign disqualified on identification). The adopted
option-1 is therefore filed here as **A9**, the next free number in the
kernel's forward-only §9 sequence (A1–A5 in
`2026-08-07-rsi-kernel-v1.1.md`; A6 criteria-lane; A7 instrument-lane; A8
re-gate, void).

### 1.4 The prior finding this document must not paper over

⚠ **A8's re-gate pre-registration §1–§2 records the OPPOSITE remedy, on a
unanimous 7-leg panel consult (2026-08-27): "the split-half statistic is
the wrong *instrument* for a clustered design, not merely a mis-set
threshold."** Its two arguments:

1. Under the frozen block design, exchangeability across the parity split
   is **true by construction**, so the statistic measures the allocation
   draw rather than the corpus.
2. The statistic is blind to the failure mode that matters — a corpus that
   is a 50/50 mixture of two world-generating processes, randomly
   allocated to halves, passes.

The operator adopted option-1 (calibrate) with that record on the table.
This document therefore does **not** relitigate the decision, and it does
**not** silently assume the panel was wrong. It makes the panel's claim a
**measured, pre-declared outcome** of the same study: §3.5 registers a
detection-power measurement against a mechanically injected composition
drift, and §7 gives a τ that is derivable-but-powerless its own verdict
(`VALID_BUT_VACUOUS`) which **does not license adoption** and routes
straight back to the memo's option-2 / option-3. Calibrating a check
cannot be allowed to launder it into legitimacy.

### 1.5 Constraints inherited from the A8 disqualification

`docs/preregistration/2026-08-30-a8-path-forward.md` §3 is binding here:

- The sealed corpus is a **pilot / feasibility study, permanently**. It may
  not be pooled with any future corpus; every number in it is exploratory.
- **The operator has seen the winning-lever cell** (`A + D +
  abstention-as-failure`, 0.0×, against 2.5×–44.8× elsewhere). Nothing
  operator-chosen may depend on quantities only that knowledge could
  supply. §4 enumerates every choice in this document against that test.
- Every parameter must be fixed **before** the corpus it is applied to
  exists. §4 is the audit of that claim.

**Disclosed pilot-informed choices in this document** (per the A7 §1
design-provenance-disclosure convention): the §3.4 validity band edges and
the §2.4 nuisance-rate grid centres are anchored on numbers published in
the F1 forensic and the A8 path-forward. Both are used **only** to define
*refusal* regions and a *reported* sensitivity grid — neither can make a
favourable outcome more likely, and both are pinned here before any C4
corpus exists. The complete enumeration of every forensic-aggregate use —
including the planning-side §3.1 density anchor and the report-side §8
prediction anchors — is §4.4.

---

## §2 Design

### 2.1 The estimand

For a sealed A7 corpus, the composition check's split-half sub-statistic is

```
d(stream, class) = | rate_even(stream, class) - rate_odd(stream, class) |
```

over `stream ∈ {f, a_own, a_null}` and `class ∈ A7_COMPOSITION_CLASSES =
(gated_scored, abstained, duplicate, invalid_artifact, ineligible,
error)` — **18 comparisons**, each tested against the same τ, with the
check failing if **any** of them breaches.

**A9's estimand is therefore the family-wise maximum**

```
d_max = max over all 18 (stream, class) pairs of d(stream, class)
```

and **not** the marginal `a_null/ineligible` statistic the forensic
analysed. This is forced by reading the gate rather than the failure
report: `check_a7_composition` loops all three streams and all six
classes. Controlling the marginal comparison at 10% would leave the
check's own false-fire rate at up to `1 − 0.9^18 = 0.85` were the
comparisons independent (they are not — they are strongly negatively
dependent, since the six class rates sum to 1 — which is exactly why the
family-wise rate must be **measured**, §3.3, rather than bounded by a
correction formula).

**Consequence for the forensic anchor, stated so it is not mis-read:** the
forensic's `≈0.065` is a **95%** bound on **one** comparison, by
**permutation**, at **block** grain. A9's τ is a **90%** bound on the
**family-wise max**, by **cluster bootstrap**, at **trajectory** grain.
Two of those four differences push the number up and two push it down.
`0.065` is an anchor for a *validity band*, never a target.

### 2.2 The pipeline-null corpus generator — how, and why it is H₀

**Mechanism (no reimplementation).** A C4 corpus is produced by the
**frozen A7 collection path itself**, with exactly one substitution: the
generator argument. `_collect_a7_trajectory` in
`src/sibyl/research/rsi_experiment/a7_collector.py` is generator-agnostic
— it calls `generator.propose(proposal_seed, lines)` and assigns every
status from the frozen gate. Binding that argument to
`NullJitterGenerator` (`generators.py`) instead of
`A7LlmDensityGenerator` yields a full A7 corpus with **zero LLM calls**
and with the channel, the world cadence, the eligibility ring, the
tail-floor envelope, the identity guard and the six-class taxonomy all
running verbatim.

**Seam correction, recorded before signature takes effect (2026-09-02):**
the frozen collector's row invariant requires `params` on every
non-abstain proposal (`a7_collector.py:377-378` raises `InvalidArtifact`
when `proposal.params` is empty, and `a7_row_valid` enforces
`(params is not None) == (status in _PARAM_STATUSES)`), while the frozen
`NullJitterGenerator.propose` returns `Proposal(ladders, taxonomy)` with
`params=None`. A bare binding therefore yields a degenerate all-
`invalid_artifact` corpus — not the corpus this section describes, and
§2.3's "invalid_artifact → never" row already presupposes otherwise. The
binding accordingly goes through a **thin params-exposing seam wrapper**
(A9-side code; the frozen files stay byte-untouched): it calls the frozen
`propose`, re-derives the generator's own `(nu, scale_mult, shift_sd)`
triple from the identical `random.Random(f"jitter:{seed}")` recipe, and
attaches that triple as `params`. Because the recipe is duplicated rather
than shared, the wrapper's identity is **executed, not asserted**: per
corpus, the re-derived triple must rebuild — through the same
`FittedGeometry` transform — ladders byte-identical to the frozen
proposal's, else STRUCTURAL_REFUSAL. This changes no draw, no status
path, and no gated value: the `params` are the draws the frozen generator
already made, exposed so the frozen row invariant holds.

**Why that instantiates H₀ for this statistic.** `NullJitterGenerator`'s
docstring and signature are the argument, not an assumption:

> *"Outcome-free by construction; ignores feedback ENTIRELY — a null
> generator that adapted would not be null."*
> `def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002`

The `feedback` parameter is provably unused (the `ARG002` suppression is
the lint proving it). Proposals are i.i.d. draws from the frozen A3-4 box
(`nu ~ exp(U(ln 2.1, ln 50))`, `scale_mult ~ exp(N(0,0.25))`,
`shift_sd ~ N(0,0.25)`, both rejection-sampled into the box, one draw per
proposal), seeded by slot coordinates — the null-draw key pinned
verbatim from the frozen code: the `collection_seed(master_seed,
"a7-proposal", rnd, stream, cidx, block, slot)` call inside
`_collect_a7_trajectory`
(`src/sibyl/research/rsi_experiment/a7_collector.py`, one of the §6.1
sha-pinned frozen surfaces; ":362" as a locator hint only), so the draws
are **stream-differentiated by frozen code**, not by any choice A9
makes. A slot's status therefore depends
on its world and its own draw, and on **nothing about which parity half it
lands in** — which is precisely the null the split-half statistic tests.

**And it preserves the clustering, which is the whole F1 finding.**
Worlds redraw per block (20 slots) under the frozen §2.6 cadence, shared
across the three streams at the same index; `ineligible_tail_floor` is
largely a world property, so the block-level correlation the forensic
measured at ICC 0.66 is reproduced by mechanism, not injected by
assumption. The realized ICC of each C4 corpus is a reported artifact
(§6.3) — an ICC far from the pilot's would itself be a finding.

**Under H₀ the three streams differ only in the token field**, which no
longer influences anything, so any cross-stream difference in `d` is pure
sampling noise. That is the second justification for taking the max over
streams (§2.1) rather than treating them as three separate tests. Worlds
are **shared across the three streams** at the same index, so the §3.1
stratified bootstrap's cross-arm independence is an approximation whose
realized calibration effect is bounded empirically by the §3.3 `FF_gate`
measurement; the
cross-stream class-rate correlation is reported as a diagnostic (§6.3,
expected positive — world-driven).

### 2.3 What the null generator structurally cannot produce

Four of the six composition classes are model/infrastructure artifacts a
mechanical generator cannot originate. Read off the frozen collector's
status assignment:

| class | mechanism | under `NullJitterGenerator` |
|---|---|---|
| `gated_scored` | gate scores the proposal | ✅ produced, world-clustered |
| `ineligible` | identity guard / tail-floor envelope / proximity ring | ✅ produced, world-clustered |
| `duplicate` | canonical 6-decimal key collision | ~0 (continuous draws) |
| `abstained` | `propose()` returns `None` | never |
| `invalid_artifact` | `InvalidArtifact` raised on the reply | never |
| `error` | any pipeline exception (CLI retries exhausted) | ~0 |

Setting the four absent classes to zero would **deflate `d_max`** and
yield a τ that is too tight — the anti-conservative direction, the exact
class of error A9 exists to repair. They are therefore **injected**.

### 2.4 Nuisance injection — a declared grid, not a point choice

Injection is implemented as a **generator decorator**, so the frozen
collection/gate/eligibility path stays byte-untouched: a wrapper around
`NullJitterGenerator` whose `propose` returns `None` with probability
`p_abstain`, raises `InvalidArtifact` with probability `p_invalid`, raises
a generic exception with probability `p_error`, and re-emits a previously
seen `params` dict with probability `p_dup`, each from a dedicated
per-slot RNG stream (§4.3). The generator is the one object A7 §2.6
already parameterizes per arm; substituting it is not a change to the
frozen instrument.

**Centre rates** (the pilot's measured marginals, `2026-08-30-a8-path-forward.md` §2,
n = 11,520; disclosed as pilot-informed per §1.5):

```
p_abstain  27/11520 = 0.00234
p_error    24/11520 = 0.00208
p_dup      62/11520 = 0.00538
p_invalid  (492-383)/11520 = 0.00946   <- POST-parser-fix residual (#2027)
```

`p_invalid` uses the residual after the deterministic re-parse recovers
383 of 492 slots, because the fresh corpus this τ will govern is collected
after #2027, and registering the pre-fix 0.0427 would calibrate against a
bug that no longer exists.

**The grid, and the aggregation rule, both fixed here:** τ is derived at
**three** nuisance cells — `0.5×`, `1.0×`, `2.0×` the centre vector — and
**every cell is reported**. The adopted τ_min is the **maximum over the
three cells**, because the registered failure direction of this gate is
*false TERMINAL* (a too-tight τ), so the conservative aggregate is the
most permissive one. This is the A8 path-forward §5b discipline ("register
a multiverse, not the winning cell") applied to a nuisance parameter, and
it removes the point-estimate degree of freedom entirely.

Injection is **i.i.d. per slot** — the least-clustered assumption
available, so these four classes contribute the *smallest* variance they
can to `d_max`. §5 names the residual risk this leaves.

### 2.5 Corpus size — derived from the frozen geometry, not chosen

A9 does not get to pick `n`. τ binds at the round-6 cap (that is where a
breach is TERMINAL rather than an extension), so the calibration corpus is
**one full-geometry A7 corpus at the cap**. From the frozen driver's own
docstring (`scripts/rsi_a7_collect.py`, sha `de1e0718…`: *"three streams ×
16 trajectory-units × 2 blocks × 20 slots = 1,920 calls/round … rounds min
3 / cap 6"*) and `A7_CONSTANTS` (`block_slots = 20`, `min_rounds = 3`,
`max_rounds = 6`, `streams` = 3, K = 8, H = 2):

```
slots per trajectory      = H x block_slots      = 2 x 20      =    40
trajectories/stream/round = 640 / 40                           =    16
calls per round           = 3 x 16 x 40                        = 1,920
--- at the round-6 cap ---
slots per stream          = 6 x 640                            = 3,840
rows per corpus           = 3 x 3,840                          = 11,520
trajectories per stream   = 6 x 16                             =    96
blocks per stream         = 3,840 / 20                         =   192
```

Parity is a **trajectory-level** split (`collection_index` indexes the
trajectory unit; `trajectory_count` keys on `(round, collection_index)`),
so at the cap each parity half holds **48 trajectories = 96 blocks = 1,920
slots per stream** — reproducing the forensic's "0 of 192 blocks contain
both parities" by construction rather than by luck.

**48 clusters per parity arm is few.** That is not a defect of the
calibration; it is the design as frozen, and it is the whole reason a
cluster-aware τ is needed. A9 does not *assert* that a bound estimated
from 48 clusters is stable — it **measures** the realized operating
characteristic of the resulting τ over an independent replicate family
(§3.3), which absorbs the estimator's own sampling error into the
validated quantity. That is the direct repair of the third defect that
killed A8's window (`expected` differenced as though exact, ignoring its
own SE).

### 2.6 The code seam — the frozen check functions, never a reimplementation

The statistic is computed by the frozen methods, imported, not copied:

```python
# statistic — frozen, sha 1ac6d65d… / a7_collector sha 4b910647…
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7_COMPOSITION_CLASSES
from sibyl.research.rsi_experiment.a7_collector import A7_STREAMS
rates = {(s, p): corpus.composition_rates(s, collection_parity=p)
         for s in A7_STREAMS for p in (0, 1)}
d_max = max(abs(rates[(s, 0)][c] - rates[(s, 1)][c])
            for s in A7_STREAMS for c in A7_COMPOSITION_CLASSES)

# gate — frozen, sha 6fab5049…
from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_composition

# constants — frozen, sha 57b52610…
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
```

The parity rule, the six-class taxonomy, the `_cls` ineligible-grouping
and the `or 1` denominator all come from `A7Corpus`. A9 contributes only
the `abs(...)` difference and the `max`, which is the one line
`check_a7_composition` already contains.

**Seam verification is executed, not asserted** (the "a fake that doesn't
model the API can't catch API bugs" class). For every C4 corpus the study
runs a round-trip against the real gate and refuses (exit 1) on mismatch:

```python
eps_pp = 1e-6                      # 1e-8 in rate units: 10^9 x double-precision dust
lo = {**A7_CONSTANTS, "composition_band_pp": 100.0 * d_max - eps_pp}
hi = {**A7_CONSTANTS, "composition_band_pp": 100.0 * d_max + eps_pp}
assert "split-half" in     check_a7_composition(corpus, lo).detail
assert "split-half" not in check_a7_composition(corpus, hi).detail
assert breaching_keys(lo) == argmax_keys      # pin the SET, not just the inequality
```

i.e. `d_max` must be exactly the band value at which the frozen check
flips, and the comparisons that breach at `d_max − ε` must be exactly the
argmax set. Pinning the *set* and not only the inequality is the
"a bare `a > b` was satisfied by float dust" guard.

**Scope of the seam, stated:** `check_a7_composition` ORs a second
sub-check — `_strictly_monotone` over `per_round_rates` — into the same
`CeilingResult`. A9 calibrates **only** the split-half sub-check. The
monotone sub-check is unchanged, and its own null fire-rate is measured
report-only (§6.3, §7.4).

### 2.7 Verification the corpus is a real A7 corpus

Each C4 corpus is written in the A7 row schema and loaded through the
**frozen strict loader** `A7Corpus.load`, which validates cardinality,
contiguity, schema, world identity (`world_block_id` canonical) and
PASS-as-status. A corpus the frozen loader refuses is a structural
refusal (exit 1), never a calibration datum.

---

## §3 The derivation

### 3.1 τ_min — the false-fire floor (the adopted option-1 estimator)

Per the adopted text, τ is re-derived *"by the same day-block bootstrap
discipline as A3-2's n_min (90% one-sided upper bound on the null
spread)."* A3-2 (`2026-08-07-rsi-kernel-v1.1.md` §11) computes σ_p as a
**one-sided 90% upper confidence bound** from a **day-block bootstrap that
preserves the correlated unit**, on development data, before block 1.

A9's transposition, unit-for-unit:

| A3-2 | A9 (C4) |
|---|---|
| σ_p (per-event log-score SD) | `d_max` (family-wise split-half spread) |
| day-block, preserving BTC/ETH pairing | **trajectory**, carrying its two blocks intact |
| dev data, pre-block-1 | pipeline-null corpus, pre-collection |
| one-sided **90%** upper bound | one-sided **90%** upper bound |
| max over a panel of density pairs | max over the §2.4 nuisance grid |

**The cluster unit is the TRAJECTORY, and it is not A9's choice** — A7
§2.6 v2.1 fixes it: *"the atomic cluster for every fold, bootstrap, and
replicate redraw is the TRAJECTORY (carrying its two blocks intact)"*,
because the two blocks of one trajectory share the generator's feedback
history. The forensic's block-grain permutation is the coarser design's
finer unit; using the registered trajectory grain is mildly conservative
(wider bound) and removes a free parameter.

**Procedure**, fixed here:

1. Generate C4 corpus index 0 (§4.3 seed protocol), at each of the three
   nuisance cells.
2. Stratified cluster bootstrap: within each `(stream, parity)` arm,
   resample its 48 trajectories **with replacement**; recompute
   `rate_even`, `rate_odd` and hence `d_max`. This preserves the design's
   parity strata and its cluster structure simultaneously.
3. `B = 10,000` resamples.
4. `τ_min(cell)` = the empirical **90th percentile** of the bootstrap
   `d_max` distribution.
5. `τ_min = max over the three nuisance cells`.
6. **`τ = ceil(τ_min, 3 decimals)`** — rounded **up**, so rounding can
   never tighten the gate below its own false-fire floor.

**Why B = 10,000.** τ is pinned to 3 decimals, so Monte-Carlo jitter must
sit below half the last pinned digit (5e-4). `σ_d = 0.03372` enters this
chain as an **exact input constant** — the F1 forensic's cluster-aware
SE, quoted to 5 decimal places (§1.2). At that scale the 90th percentile
of a half-normal sits at `z₀.₉₅ σ_d ≈ 0.0555` with `z₀.₉₅ = 1.6449` and
density `f = 2φ(z₀.₉₅)/σ_d = 6.1172` (both displayed rounded; the chain
uses them unrounded), so the quantile's MC standard error is
`sqrt(0.9·0.1/B)/f`:

```
B =  2,000   MC SE 0.001097     B = 10,000   MC SE 0.000490   <-
B =  4,000   MC SE 0.000775     B = 20,000   MC SE 0.000347
minimum B for MC SE <= 0.0005:  9,621
```

The minimum-B figure follows from the **unrounded** chain — the
2-digit rounding `6.12` would put it at 9,612, not 9,621 — so the
arithmetic uses both z and f unrounded (`z₀.₉₅ = 1.64485…`, from which
`f = 6.1172…`) and only *displays* them to the digits above.
`f` is a planning-side forensic anchor (§4.4): it sizes `B` and never
touches τ's value. The **realized** density at the q90 of the derivation
corpus's bootstrap ECDF is computed and reported in `c4_derivation.json`,
so the anchor's adequacy is itself a measured artifact rather than an
assumption.

10,000 is the smallest round value clearing the requirement, and it
matches the kernel's own 10,000-resample convention for a primary
statistic (§2 falsifier, BCa).

**Nominal level 0.10 is inherited, not chosen:** it is the A7-Q1
operator-signed `alpha_pass = 0.10` and A3-2's own one-sided 90% bound.

### 3.2 τ_max — the materiality ceiling (declared, independent of C4)

The A8 re-gate's panel finding is binding methodology here: *"A margin
derived from a power target alone is bounded only from BELOW, so it can
always be widened until the gate passes."* Its accepted repair was to
compute the parameter from the **intersection of two independent declared
constraints**, with an **empty window a first-class outcome that is never
a licence to widen**. A9 adopts that form.

`τ_max = 0.100`, declared from frozen A7 constants and no measurement:
`invalid_share_ceiling = 0.10` and `a_null_overflow_ceiling = 0.10` are
the tightest registered per-class share ceilings in §2.7. A split-half
tolerance at or above a class's own registered admissible width means that
class could traverse its entire legal range between halves without firing
— the split-half sub-check would then be strictly weaker than the ceiling
check sitting beside it, and would carry no independent information.

**Window rule:**

```
if tau_min <= tau_max:  tau = ceil(tau_min, 3dp)        # tightest feasible point
else:                   EMPTY WINDOW -> INVALID          # never a licence to widen
```

### 3.3 The measured operating characteristic (H₀ family)

A derived bound is a claim about a false-fire rate. A9 **measures** it
rather than trusting the bootstrap's asymptotics at 48 clusters — the
standing lesson that every gate's null must be simulated once before the
gate is believed.

**The gate is measured at the BINDING cell** — the nuisance cell whose
q90 set τ_min in §3.1 step 5. That cell is mechanical (the argmax over
the three cells), is recorded in `manifest.json` the moment the
derivation completes, and involves no operator choice. Measuring
`FF_gate` anywhere else would validate τ against a null it was not
derived from: a τ bound by the 2.0× cell, tested at 1.0×, reads
artifactually low and §7.4 would then mis-attribute the miss to the
bootstrap.

One consequence of the argmax is a mild **winner's curse**: selecting
the largest of three noisy q̂90s biases the selected cell's estimate
upward, so `FF_gate` is expected to sit slightly **below** nominal — the
conservative direction. The effect is material only when the cells are
near-tied, which is exactly where the cell choice is immaterial.

- `R₀ = 1,000` **independent** full-geometry C4 corpora (indices 1…1000,
  §4.3), generated — or re-dosed: same corpus seeds, nuisance injection
  re-drawn at the binding rates — at the **binding cell**, disjoint from
  corpus 0.
- For each, compute `d_max` through the §2.6 seam.
- **Measured false-fire rate** `FF_gate = #{d_max > τ} / R₀`.
- **Acceptance interval, declared here: `FF_gate ∈ [0.05, 0.15]`.** At a
  nominal 0.10 the Monte-Carlo SE at R₀ = 1,000 is
  `sqrt(0.1·0.9/1000) = 0.00949`, so the interval is ±5.27 MC SE — wide
  enough that noise alone cannot invalidate, tight enough to catch the
  failure modes that matter (a family-wise blow-up toward 0.85, or a
  degenerate 0.00).
- `FF_gate` outside `[0.05, 0.15]` ⇒ **INVALID**.
- **Report-side, additionally:** `FF_1.0×` — the same `R₀` family
  re-dosed at the `1.0×` (deployed-null) cell — is measured and reported
  **with its binomial CI**. When the binding cell IS the 1.0× cell the
  two numbers coincide. `FF_1.0×` gates nothing in A9; it is the
  deployed-null false-fire number the §7.2 A10 amendment must carry.

**Artifact identity and pairing, fixed here.** The H₀ family's artifacts
are keyed by nuisance cell (e.g. `h0/r=0042/cell=2.0x/`), and the
analysis loaders never pool rows across cells. `FF_gate` and `FF_1.0×`
are computed from the **same corpus/world seeds** (`seed(r)`,
`r = 1…1000`) re-dosed per cell — common random numbers, the nuisance
draws independent given the cell — so the two rates are **paired**.
Each marginal binomial CI is valid on its own, but the pair does not
support an independent-comparison reading; the discordant-pair count
(McNemar-style) is reported in `c4_diagnostics.json` as the paired
diagnostic.

This measurement is what makes the corpus-0 bootstrap's own sampling error
harmless: the quantity validated is the realized behaviour of the **final
adopted τ**, not the accuracy of the estimator that proposed it.

### 3.4 The validity band on τ_min

A distinct instrument from the window, with a distinct job: the window
asks *is the resulting gate useful*; the band asks *is this derivation
believable at all*.

**`τ_min ∈ [0.030, 0.130]`, declared here. Outside ⇒ INVALID — investigate,
never adopt.**

- **Lower edge 0.030** = the incumbent `composition_band_pp = 3.0`. A
  derived floor at or below the incumbent would *refute* F1's central
  finding (that 0.030 is mis-specified low) using a corpus built to
  reproduce the same clustering. That is a contradiction between two
  measurements, not a calibration result: the null generator, the ICC
  reproduction, or the forensic is wrong, and which one must be
  established before any constant moves.
- **Upper edge 0.130** = `2 × 0.0651`, twice the forensic's published
  block-preserving p95. The family-wise max over 18 negatively-dependent
  comparisons at a 90% rather than 95% level should exceed the marginal
  0.065 modestly; a floor above 2× cannot be explained by that inflation
  and implicates the generator or the statistic. It is also past the point
  of usefulness: `0.130` is `1.47 ×` the pilot's own a_null ineligible base
  rate of `0.0883`, so a tolerance that wide could not distinguish a 0%
  ineligible half from a 17.6% one.

Note the two instruments overlap deliberately: `τ_min ∈ (0.100, 0.130]`
passes the band but **empties the window**, and is INVALID by §3.2. Both
conditions must hold.

### 3.5 Detection power (H₁ family) — §1.4's panel finding, made measurable

If the A8 panel is right that the split-half null is true by construction,
then a correctly calibrated τ produces a check that never fires — a
formality, not a gate. A9 measures that directly.

- `R₁ = 1,000` corpora (indices 2001…3000, §4.3) generated like the H₀
  family but with the nuisance dose **pinned at the `1.0×`
  (deployed-null) cell** and with the injected drift applied: the
  `a_null` stream's ineligible-producing rate is shifted by
  `Δ_detect = 0.100` in absolute share **between parity halves** (odd
  half up, even half down, split symmetrically), implemented in the same
  generator decorator as §2.4 and deliberately violating H₀.
- `Δ_detect = 0.100` is not a free choice: it is the same registered
  `a_null_overflow_ceiling` / `invalid_share_ceiling` constant that sets
  `τ_max` in §3.2.
- The cell is pinned to `1.0×`, not the binding cell, because `POW` is
  the **deployed** check's power: the deployed null is the 1.0× cell,
  and τ is the adopted constant regardless of which cell derived it.
- **Measured power** `POW = #{d_max > τ} / R₁`.
- **Declared floor: `POW ≥ 0.80`.** Below it, the outcome is
  `VALID_BUT_VACUOUS` (§7.3) — τ is derived and honest, and the check it
  parameterizes cannot detect a drift the size of the instrument's own
  tightest registered ceiling.
- **Boundary operating characteristic, stated for the record:** the
  floor applies to the *point estimate* of `POW` at `R₁ = 1,000`. At a
  true power of exactly 0.80 the study passes the floor ~50% of the
  time; at a true 0.85 it passes ≈99.9%. That harshness errs in the
  conservative direction — the verdict it produces on a miss
  (`VALID_BUT_VACUOUS`) licenses nothing.

### 3.6 The H₁′ blindness cell — report-only, gates nothing

§1.4's second panel argument is that the split-half is **blind** to a
parity-symmetric world-mixture: drift applied equally to both parity
halves leaves `d` untouched. A9 registers that blindness as a number
rather than an assertion.

- `R₁′ = 200` corpora (indices 3001…3200, §4.3), generated identically to
  the H₁ family — hence at the same pinned `1.0×` (deployed-null) cell —
  **except** that the same `Δ_detect = 0.100` shift is
  applied **equally to both parity halves** (parity-SYMMETRIC — the
  failure mode the A8 panel says the split-half cannot see), in the same
  generator decorator.
- **Reported** `POW′ = #{d_max > τ} / R₁′`, with its binomial CI, in
  `c4_diagnostics.json`.
- **Registered expectation: `POW′ ≈ FF_1.0×`** — the same-cell
  comparator (both sit at the `1.0×` cell) — the check sees nothing: a
  parity-symmetric shift is invisible to a between-half statistic, so
  its fire rate should sit at the null level. "≈" is descriptive only —
  no equivalence threshold is pre-specified, and both numbers are
  reported with their binomial CIs.
- **This family gates NOTHING.** No verdict reads it. Its sole purpose is
  to convert the A8 panel's blindness finding from an assertion into a
  registered number that the §7.2(2) fresh-collection pre-registration
  must confront.

---

## §4 Identification

### 4.1 Every operator-choosable parameter, fixed by this document

| # | Parameter | Value | Fixed by | Could the winning-lever knowledge reach it? |
|---|---|---|---|---|
| 1 | Statistic | family-wise `d_max` over 18 (stream, class) pairs | §2.1, read off frozen `check_a7_composition` | No — dictated by the frozen gate's loop |
| 2 | Cluster unit | trajectory | A7 §2.6 v2.1, pre-existing | No — registered before run 4 |
| 3 | Split rule | even/odd `collection_index` parity | frozen `A7Corpus.composition_rates` | No — frozen code |
| 4 | Confidence level | one-sided 90% | A3-2 discipline + A7-Q1 `alpha_pass = 0.10` | No — both pre-date run 4 |
| 5 | `B` | 10,000 | §3.1 arithmetic (MC SE ≤ 5e-4 at 3 dp) | No — derived from the pin, not the data |
| 6 | Corpus size | 11,520 rows, 96 traj/stream | frozen geometry at the cap, §2.5 | No — the instrument sets it |
| 7 | `R₀`, `R₁`, `R₁′` | 1,000 / 1,000 / 200 (H₁′ report-only) | §3.3 MC-SE arithmetic; §3.6 | No |
| 8 | Nuisance rates | 0.5× / 1.0× / 2.0× of the §2.4 centre vector; **max** over cells | §2.4; all three reported | Partially — centres are pilot marginals; disclosed §1.5. The *aggregation rule* (max) is fixed here and is the conservative direction, so no cell can be selected after the fact |
| 9 | `τ_max` | 0.100 | frozen `invalid_share_ceiling` / `a_null_overflow_ceiling` | No — a frozen A7 constant |
| 10 | Validity band | [0.030, 0.130] | incumbent τ; 2 × forensic p95 | Partially — pilot-anchored; disclosed §1.5. Defines a **refusal** region only; cannot make a pass more likely |
| 11 | `FF_gate` interval | [0.05, 0.15] | §3.3, ±5.27 MC SE of the nominal 0.10; gated at the binding cell | No |
| 12 | `Δ_detect` | 0.100 | the same frozen ceiling as `τ_max` | No |
| 13 | `POW` floor | 0.80 | conventional power floor, declared pre-data | No |
| 14 | Rounding | ceil to 3 dp | §3.1; direction stated (never tightens) | No |
| 15 | Master seed | `A9_MASTER_SEED = 20260902` | §4.3 | No |
| 16 | `FF_1.0×` | report-only; gates nothing — the deployed-null false-fire number A10 carries | §3.3 | No |

### 4.2 What the operator's winning-lever knowledge could bias, and why it cannot reach A9

The operator has seen that `A + D + abstention-as-failure` is the one
passing cell of the A8 lever grid. That knowledge bears on **the treatment
of `abstained` and of the `tail_floor` population** in an *estimand* — the
two things A8 path-forward §4 declares "not registrable as a primary
estimand".

Neither is an A9 quantity:

- A9 has **no estimand about abstention or tail-floor population**. Its
  estimand is the sampling spread of a composition statistic under a null
  generator, and both classes enter only as (i) a nuisance rate on a
  declared 3-cell grid whose aggregation is `max`, and (ii) one of six
  classes inside a max that is dominated in practice by `gated_scored`
  (whose share is ~0.905 and whose deviation is the negative sum of the
  others).
- The direction of influence is pinned: a *larger* abstain/invalid rate
  yields a *larger* `d_max` yields a *looser* τ. That direction is
  bracketed above by `τ_max` (§3.2) and by the band's upper edge (§3.4),
  both declared here, and it is checked from the other side by the §3.5
  power floor. There is no setting of the nuisance rates that produces
  adoption of a τ that fails either bracket.
- A9 cannot change any lever. Its only licensed output (§7.2) is a
  proposal to move one constant; the multiverse/upstream constraints of
  A8 path-forward §5a/§5b bind the *collection* pre-registration that
  would follow, and are untouched here.

### 4.3 Seed protocol

`A9_MASTER_SEED = 20260902`, pinned here. **Deliberately ≠ `20260828`**,
the A7 lineage master seed: reusing it would regenerate run 4's exact
world sequence and condition the calibration on the very draws that
produced the observed failure. A9 must average over world draws, not
condition on one. (The A7 lineage's own frozen `master_seed` is
**unchanged**; A9 is a calibration, not a collection under A7.)

Per-corpus seed, deterministic and pinned before any generation:

```
seed(r) = int.from_bytes(sha256(f"a9-c4|{A9_MASTER_SEED}|{r}".encode()).digest()[:8], "big") % 2**32
```

Index allocation, fixed here:

```
r = 0            derivation corpus (the bootstrap corpus), 3 nuisance cells
r = 1 .. 1000    H0 operating-characteristic family      (disjoint from r=0)
r = 1001         seam-verification SACRIFICIAL corpus (§6.1.4) —
                 excluded from every analysis family
r = 1002 .. 2000 unallocated (reserved)
r = 2001 .. 3000 H1 detection-power family                (disjoint from all above)
r = 3001 .. 3200 H1' parity-symmetric blindness family    (§3.6, report-only)
```

The analysis iterators are **closed integer intervals** — `[1, 1000]`,
`[2001, 3000]`, `[3001, 3200]` — that structurally exclude `r = 1001`;
the driver asserts the exclusion (an explicit `1001 not in` check over
every analysis family) rather than relying on the table above.

Bootstrap RNG seed: `sha256("a9-c4-bootstrap|20260902")`, same reduction.
Nuisance-injection RNG: a per-slot stream keyed
`f"a9-nuisance|{seed(r)}|{stream}|{round}|{cidx}|{block}|{slot}"`, so
injection is reproducible and independent of the proposal stream.

### 4.4 The sealed corpus is not an input — every use of its aggregates, enumerated

Stated as an operational invariant, not an intention: the C4 driver takes
**no path argument** that could reach `data/research/rsi_run4_a7/`, and a
pre-flight assertion refuses (exit 1) if that directory is readable from
the process's working set.

No sealed **row** is ever read. Sealed-run / forensic **aggregates** do
appear in this document, and the honest accounting is an enumeration,
not the earlier "declared band edges only" phrase:

| | Aggregate used | Side | Where |
|---|---|---|---|
| a | validity-band edges (incumbent 0.030; 2 × forensic p95 → 0.130) | **refusal-side** — can only produce INVALID, never a τ | §3.4 |
| b | density anchor `f = 6.1172` (from forensic σ_d = 0.03372), sizing `B` | **planning-side** — sizes compute; does not touch τ's value | §3.1 |
| c | prediction anchors (forensic marginal 0.065; pilot ICC 0.6611) | **report-side** — registered predictions, losable | §8 |
| d | nuisance-grid centre rates (pilot marginals; disclosed §1.5) | grid centres — aggregated by max over cells, every cell reported | §2.4 |

**The invariant, stated honestly: forensic aggregates never enter τ's
formula as a number.** They size its precision (b), adjudicate its
validity (a), predict its outcome (c), and define the null cells it is
derived against (d) — the last aggregated by max over cells, with every
cell reported. That is the one use A8
path-forward §4 leaves open ("engineering fixes, sampling design … and the
burned-pilot status of this corpus" are registrable).

---

## §5 What this cannot establish

1. **Nothing about the RSI claim.** A7 produced no observation of the
   primary endpoint; A9 produces none either. Kernel §2's estimand,
   §2.8's endpoints, the bar, the BarCertificate and the criteria
   machinery are all untouched.
2. **A6's terminal stands.** `pass_fraction_endpoint_inviable_at_feasible_scale`
   is unaffected. The programme's only power evidence is unchanged.
3. **τ transfer risk — named honestly.** τ is calibrated on a corpus whose
   composition is generated *mechanically*. A real corpus's `abstained`,
   `invalid_artifact`, `error` and `duplicate` classes are produced by a
   model and an infrastructure whose failures may **cluster** — a model
   that refuses tends to refuse in runs, a CLI that exhausts retries tends
   to do so in bursts, and both correlate within a trajectory. §2.4
   injects them **i.i.d.**, which is the least-clustered assumption. The
   0.5×/2.0× grid covers error in the *marginal rates*; it does **not**
   cover error in the *clustering structure*. If real nuisance classes
   cluster, the true null spread on a real corpus exceeds A9's τ and the
   gate can still false-fire. This is the single largest threat to A9's
   external validity and no part of this study can close it.
4. **τ is calibrated at the round-6 cap only.** At rounds 3–5 the null
   spread is larger, so the same τ fires more often. That is the *safe*
   direction — a breach below the cap is an extension, which is the
   designed response; only a breach *at* the cap is terminal — but it does
   mean A9 controls the false-TERMINAL rate and **not** the
   false-EXTENSION rate, and a lineage running under the new τ should
   expect extensions at rounds 3–5 more often than 10% of the time.
5. **It cannot answer the forensic's §7 question.** Whether a cluster-aware
   tolerance is *achievable at affordable n* is separate. A9 guarantees by
   construction that a *null* corpus passes ~90% of the time; that says
   nothing about whether a *real* corpus with genuine composition drift
   can clear it at 192 blocks. §3.5's power measurement is the closest
   this study comes, and it addresses detectability, not affordability.
6. **It does not validate the rest of the composition check.** The
   `_strictly_monotone` per-round sub-check is unchanged and uncalibrated;
   its null fire-rate is measured report-only (§6.3) and constrains what
   §7.2 may claim, but A9 does not license changing it.
7. **It cannot rehabilitate the split-half statistic as a design.** If
   §1.4's panel finding is right, a well-calibrated τ yields a check that
   is correct and useless. §3.5 is designed to say so out loud rather than
   let a derived number imply otherwise.

---

## §6 Launch protocol and artifacts of record

### 6.1 Preconditions (each verified before any generation; failure ⇒ exit 1)

1. **Operator signature recorded in §9.** Without it the driver refuses.
2. **Freeze tripwire.** Re-verify, at run time, the sha256 of every frozen
   surface A9 imports, against the A7 freeze record (P-A7-7c):
   `a7_sufficiency.py 6fab5049…`, `a7_corpus.py 1ac6d65d…`,
   `a7_constants.py 57b52610…`, `a7_collector.py 4b910647…`,
   `a7_channel.py f337969c…`, `generators.py b340a012…`,
   `gate.py 1e144b00…`, `worlds.py 204d7704…`, `state.py 4668bef0…`,
   `corpus_sufficiency.py 850316e9…`, `rsi_build_geometry.py ae411244…`.
   *(Four of these re-verified in this checkout on 2026-09-02 —
   `rsi_a7_collect.py de1e0718…`, `a7_sufficiency 6fab5049…`,
   `a7_corpus 1ac6d65d…`, `a7_constants 57b52610…` — match the freeze
   record exactly.)*
3. **Pinned geometry.** The frozen run-3 geometry, sha
   `73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f`.
4. **Seam round-trip** (§2.6) passes on the **sacrificial corpus** at
   reserved index `r = 1001` (§4.3) — generated **first**, before the
   derivation corpus, at the **fixed `1.0×` cell**, so the precondition
   cannot depend on the not-yet-known binding cell — allocated as the
   seam-verification sacrificial corpus, **excluded from every analysis
   family** — so the precondition's own `d_max`/argmax computation is
   never run against a corpus any analysis reads, and its `d_max`/argmax
   are never compared to τ. The per-corpus seam executed during
   analysis (§2.6) is unchanged.
5. **Sealed-corpus isolation** (§4.4) asserted.
6. **Feasibility probe, pre-declared.** Time one full corpus at the frozen
   geometry on gmk and publish the measurement. If the projected wall
   clock for the **worst-case** corpus count —
   `1 + 1 + 2R₀ + R₁ + R₁′ = 3,202` (derivation + sacrificial + H₀
   dosed at both the binding cell and 1.0×, the §3.3 worst case when the
   binding cell ≠ 1.0× + H₁ + H₁′) — exceeds **24 h**, the study
   **refuses (exit 1)** and the resolution is an amendment raising the
   compute budget — **never** a silent reduction of `R₀`/`R₁`/`R₁′` at
   run time. The `3,202` counts **generation-equivalents** — a re-dose
   is priced as a full corpus generation (conservative) — while §4.3
   allocates `2,202` distinct indices. And when the binding cell ≠
   1.0×, **both dose families are mandatory**: a run that cannot
   produce `FF_1.0×` for §7.2 is a **STRUCTURAL_REFUSAL**, never a
   silently smaller study.

### 6.2 Launch (gmk, compute-only, zero real-LLM calls)

The unit **must** carry the exit contract. `scripts/rsi_a7_collect.py`
documents *0 sealed / 1 refusal / 2 terminal*, and a transient
`systemd-run` unit inherits no `SuccessExitStatus`, so a scientific
non-adoption verdict is rendered as a crash and buried — the recorded
LAUNCH DEVIATION №1 root cause, and the third occurrence in this
programme (`sibyl-rsi-canary`, `sibyl-a6-collect`, and the A7 verdict that
sat unread three days, #2010). The launch command is therefore
**generated**, not remembered, via
`sibyl.monitoring.exit_contract.build_launch_argv`, and
`lint_launch_text` must return no findings against the emitted text before
launch.

```
A9 exit codes:  0 = VALID
                1 = structural refusal (hash / seam / loader / feasibility)
                2 = non-adoption verdict (INVALID or VALID_BUT_VACUOUS)
```

`--property=SuccessExitStatus=2` (or the equivalent emitted by
`build_launch_argv`) is a **launch precondition**, not a convenience.

### 6.3 Artifacts of record

Written under `data/research/rsi_a9_c4/` (gitignored), each sha256-sealed
and listed in a `manifest.json` — which additionally records the §3.3
**binding cell** (fixed mechanically by the derivation's argmax, no
operator choice) and the §7.5 **parameter-set sha** for every attempt:

| Artifact | Contents |
|---|---|
| `c4_derivation.json` | `τ_min` per nuisance cell, the max, the adopted `τ`, bootstrap distribution summary (median / p90 / p95), the realized bootstrap-ECDF density at the q90 (the §3.1 anchor check), `B`, all seeds, the runtime-verified frozen-surface sha table |
| `c4_operating_characteristics.json` | the `R₀ = 1,000` `d_max` values at the binding cell, `FF_gate` with its binomial CI, the report-side `FF_1.0×` with its binomial CI (§3.3), and the realized ICC / design effect of each corpus |
| `c4_power.json` | the `R₁ = 1,000` `d_max` values under `Δ_detect`, `POW`, its CI |
| `c4_seam_verification.json` | the per-corpus round-trip flip assertions against `check_a7_composition`, including the pinned breaching-key sets |
| `c4_diagnostics.json` | **report-only:** the `_strictly_monotone` sub-check's null fire-rate over the H₀ family; the **COMPOSITE** (split-half OR strictly-monotone) null fire-rate over the H₀ family, **per cell** — at the `1.0×` deployed-null cell with the adopted τ (the fire-rate of the check as actually deployed; the §7.2 claim rule's number) and at the binding cell; the `FF_gate`/`FF_1.0×` **discordant-pair count** (McNemar-style, §3.3); the §3.6 `POW′` blindness measurement with its binomial CI, alongside its same-cell comparator `FF_1.0×`; the report-only cross-stream class-rate correlation (expected positive — worlds are shared across streams at the same index, §2.2); the per-`(stream, class)` marginal `d` distributions; the spread of `τ̂` recomputed independently on the first 100 H₀ corpora; the trajectory-preserving permutation null as a cross-check on the bootstrap |
| `verdict.json` | one of `VALID` / `VALID_BUT_VACUOUS` / `INVALID` / `STRUCTURAL_REFUSAL`, with the deciding quantity named |

None of the report-only diagnostics gates any outcome. Adding a gate to
one of them after seeing it would be exactly the tuning this chain exists
to refuse.

---

## §7 What each outcome licenses

### 7.1 The decision, written as one predicate

```
VALID              <=>  tau_min in [0.030, 0.130]        (§3.4 band)
                    AND tau_min <= 0.100                 (§3.2 window non-empty)
                    AND FF_gate in [0.05, 0.15]          (§3.3, at the binding cell)
                    AND POW >= 0.80                      (§3.5 measured power)

VALID_BUT_VACUOUS  <=>  all of the above EXCEPT POW >= 0.80

INVALID            <=>  any of: band breach, empty window, FF_gate outside interval

STRUCTURAL_REFUSAL <=>  hash / seam / loader / isolation / feasibility failure
```

### 7.2 `VALID` licenses exactly two things, in order, and neither is collection

1. **A §-amendment to the A7-lineage instrument** (the next free number,
   A10) replacing `A7_CONSTANTS["composition_band_pp"] = 3.0` with
   `100 × τ`, filed forward-only, panel-reviewed, and operator-signed on
   its own surface. That amendment must carry on its face: the measured
   `FF_gate` **and** the deployed-null `FF_1.0×`, each with its binomial
   CI (§3.3); the measured `POW`; the report-only monotone null
   fire-rate **and the COMPOSITE (split-half OR strictly-monotone) null
   fire-rate** (§6.3); and §5.3's transfer caveat. The COMPOSITE number
   the claim rule reads is computed over the H₀ family **at the `1.0×`
   deployed-null cell with the adopted τ** — the configuration as
   actually deployed, the same re-dosed `R₀` family that yields
   `FF_1.0×`; the composite at the binding cell is also reported.
   **A10 may not use "≤10% composition false-fire" language unless that
   COMPOSITE null fire-rate meets it** — the deployed gate is the OR of
   the two sub-checks, so a calibrated split-half sitting beside an
   uncalibrated monotone half may not be quoted as a calibrated check.
   By construction the composite dominates its split-half-only
   counterpart in every cell (a union can only fire more), so the
   "≤10%" language is expected to be unavailable unless the monotone
   prong's null rate is tiny or its fires nest inside the split-half's —
   a deliberate asymmetry (conservatism), not an oversight.
2. **Then**, and only then, a **separate fresh-corpus collection
   pre-registration** — its own document, its own sign-off — which must
   independently satisfy A8 path-forward §5a (move the contested decisions
   upstream: parser #2027, retry budget, abstention decided in the
   protocol), §5b (register the multiverse with per-cell predictions,
   not a winning cell), **and a third requirement, added here: it must
   either register a cross-stream-differential instrument check (the A8
   re-gate's G1-style design) addressing the §1.4 world-mixture
   blindness, or explicitly register why it does not.**

**Non-rehabilitation clause.** `VALID` does **not** constitute an
endorsement of the split-half statistic as a drift detector beyond the
single measured axis (§3.5's parity-asymmetric shift). The §1.4
exchangeability / world-mixture finding stands **un-overridden by any
value of `POW`**: a high `POW` shows the check can see the one drift
shape it was pointed at, and §3.6's registered expectation is that it
sees nothing else.

A9 licenses **no** calls, **no** re-scoring, and **no** claim about A7's
terminal.

### 7.3 `VALID_BUT_VACUOUS` licenses nothing, and confirms §1.4

τ is derived and honest, and the check it parameterizes cannot detect a
drift the size of the instrument's own tightest registered ceiling. That
is the A8 panel's unanimous 2026-08-27 finding, reproduced as a
measurement rather than an argument. It routes to the adjudication memo's
**option-2** (redesign the a_null eligibility split / replace the
statistic with a cluster-aware one — the A8 re-gate's G1-style
cross-stream differential check is the obvious candidate, and would need
its own registration) or **option-3** (close the A7 lineage). Adopting τ
on this branch would be laundering a cosmetic check into a passed gate.

### 7.4 `INVALID` — stop, do not re-parameterize

No constant moves. The study is not re-run with different parameters;
re-running a calibration until it lands in band is the tuning the whole
chain exists to refuse. Escalate to the memo's **option-3** question:
*is the A7 lineage closeable — i.e. is the composition precondition
powerable at any affordable geometry?* — carrying the forensic's §7
arithmetic (design effect 13.6 ⇒ ~13.6× the items for the same effective
precision, or more blocks rather than more slots per block).

Which sub-condition fired is itself informative and must be reported:
a band breach implicates the null generator or the forensic; an empty
window says the check cannot be both correctly sized and informative; an
`FF_gate` breach — measured at the **binding cell**, the cell that set
τ_min — says the bootstrap does not describe this design at 48 clusters.
That attribution is only valid because gate and derivation share a cell
(§3.3). A low `FF_1.0×` under a τ bound by the 2.0× cell is **not** a
bootstrap failure and does not gate: it is the conservatism of §2.4's
max-over-cells aggregation, and it is reported, never adjudicated.

### 7.5 `STRUCTURAL_REFUSAL` is not a scientific outcome — and not a tuning channel

Fix and re-run. It carries no information about τ.

A refusal loop must not become a parameter-search loop. Therefore:

- **Re-runs after a STRUCTURAL_REFUSAL must be parameter-identical.** The
  §4.1 table values, the §3.3 `FF_gate` acceptance interval, the §3.5
  POW floor, `Δ_detect`, every seed, and the §4.3 index allocation may
  not change across a refusal. A **structural defect** is a code bug, a
  pipeline or environment failure, a wrong pinned hash, or a broken
  dependency — **never** a parameter, a seed, an interval, an index
  allocation, or a statistic definition. The only thing a re-run may
  change is the defect that caused the refusal.
- **The parameter-set sha is computed over a canonical JSON file** —
  sorted keys, fixed decimal formatting — whose constituents are
  enumerated here: every §4.1 table value, all §4.3 seeds and the index
  allocation, `Δ_detect`, the `FF_gate` acceptance interval, and the
  POW floor. The **binding cell is explicitly excluded**: it is an
  output of the derivation, not a parameter. The file's path and its
  sha256 are recorded in `manifest.json` for every attempt, so parameter
  identity across attempts is checkable from the artifacts rather than
  asserted.
- **Any parameter change requires a new signed amendment**, filed
  forward-only per §9 — never a re-run under this document.

---

## §8 Predictions, registered so they can be lost

Per A8 path-forward §5b — *"Predictions that can be lost are the only
credibility available after unblinding."*

1. **`τ_min` lands in `[0.06, 0.11]`.** Above the forensic's marginal
   0.065 (family-wise max over 18 comparisons at a coarser cluster grain),
   below 2× it.
2. **If the study reaches a non-adoption verdict via `INVALID`, the
   fired sub-condition is the empty window** — not the band, and not
   `FF_gate`. `τ_max = 0.100` sits inside the predicted `τ_min` interval
   from (1); this prediction is lost if a band breach or an `FF_gate`
   breach fires instead. It is **evaluated only when `INVALID` fires**;
   under `VALID`, `VALID_BUT_VACUOUS`, or `STRUCTURAL_REFUSAL` it is
   untested — stated so a "confirmed" cannot be claimed from a
   non-INVALID outcome.
3. **`POW < 0.80` is the single most likely reason for non-adoption.**
   The A8 panel was unanimous, and a null that is true by construction is
   hard to make sensitive. `VALID_BUT_VACUOUS` is predicted at higher
   probability than `VALID`.
4. **`gated_scored` supplies the argmax of `d_max` in the majority of
   corpora**, not `ineligible` — its share is ~0.905 and its deviation is
   the negative sum of the other five.
5. **The realized block-grain ICC of the C4 corpora lands in
   `[0.4, 0.8]`**, bracketing the pilot's 0.6611. An ICC far outside that
   would mean the mechanical generator does not reproduce the clustering
   the whole exercise depends on.

---

## §9 Forward-only note, and sign-off surface

*(forward-only; each entry filed before the amended parameter's data is
seen — kernel `2026-08-07-rsi-kernel-v1.1.md` §9)*

A9 is a **new amendment appended after this filing**. It is never an
in-place edit to the frozen `2026-08-07-rsi-kernel-v1.1.md`, to the
in-force `DRAFT-2026-08-21-instrument-lane-amendment-a7.md`, or to the
voided `2026-08-27-a8-regate-preregistration.md`. Run 4's verdict remains
TERMINAL and unaltered by it; the run-4 corpus, its `content_sha256`
`3963bfcc…` and its seal `0b342b41…` are cited, never changed.

A9 does not move a constant. It derives a candidate value and measures
that value's behaviour. The constant moves only under A10 (§7.2), on its
own signature.

### Operator decisions, recorded 2026-09-02 (panel: F17 + F18, six legs each)

- **A9-Q1 — ACCEPTED.** `POW ≥ 0.80` at `Δ_detect = 0.100` is the
  pre-registered §1.4 arbiter. Adopted with the panel's scoping, folded
  into this document: the arbiter decides `VALID` vs
  `VALID_BUT_VACUOUS`, never "right instrument vs wrong instrument"
  (§7.2 non-rehabilitation clause); the §3.5 boundary operating
  characteristic is stated; and the operator accepts the registered
  expectation that `VALID_BUT_VACUOUS` is the likelier outcome (§8(3)).
  Panel vote 5 accept / 1 no (Grok's dissent — that POW belongs in
  reported operating characteristics, not the license predicate — is
  recorded here as the minority position).
- **A9-Q2 — CONFIRMED.** `τ_max = 0.100`, as declared from the frozen
  `invalid_share_ceiling` / `a_null_overflow_ceiling`. Unanimous panel.
  An empty window is a live `INVALID` outcome and loosening after §8
  prediction (2) is the refused tuning.
- **A9-Q3 — CONFIRMED.** The 24 h compute ceiling at the §6.1.6
  worst-case count (up to `3,202` full-geometry corpora; `2,202` when
  the binding cell is 1.0×), CPU-only. Unanimous panel. Projection above
  the ceiling refuses; the resolution is a signed amendment, never a
  silent reduction of `R₀`/`R₁`/`R₁′`.

```
STATUS: REGISTERED — operator-signed. Launch licensed per §6 preconditions.
signed_by: dro (operator; decisions recorded in-session 2026-09-02,
           signature effected at the merge of PR #2093)
signed_at: 2026-09-02 (merge of PR #2093)
```

---

### Forward-only provenance note, 2026-09-05 (adjudication of a parallel registration)

A second A9 registration of the same amendment slot — a DIFFERENT τ
operationalization: `DRAFT-2026-09-02-a9-c4-tolerance-calibration.md`
(#2087, τ = nearest-rank p95) — was operator-signed from a parallel session
4 min 31 s after this document (this document/#2093 merged, signature
effected at merge, 18:20:13Z; #2087 merged 18:24:44Z; neither session could
see the other). Operator adjudication 2026-09-05: **"#2093 stands,
supersede #2087."** This document is the operative A9 registration and its
τ is the §3.1 one-sided 90% upper bound (empirical 90th percentile) on the
family-wise `d_max`; #2087's nearest-rank p95 was never the bound the
merged C4 driver (#2097) implements, and no calibration ran under either
document (the §6.1.6 feasibility probe refused before any analysis). Never
cite #2087 as the A9 registration — it licenses no A9 action. No
registered parameter of this document changed under this note; the note
necessarily changes the document's bytes and hence its sha256 — the driver
records `prereg_sha256` per attempt at run time (an artifact of record,
not a tripwire), so no stale binding arises.
