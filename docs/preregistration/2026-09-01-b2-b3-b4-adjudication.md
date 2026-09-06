# B2 / B3 / B4 — adjudication, and what each still needs

**Status:** DECISION SUPPORT for the next A8 registration. Not a
pre-registration; licenses no collection run.

**Date:** 2026-09-01

*Seven-leg panel* = the external expert-panel bridge (Gemini, OpenAI, Grok,
DeepSeek, GLM, Kimi, Mistral) the repo runs on every PR; its 2026-09-06
re-review of this document is posted on #2066.

*Conditional-(b)* = of the two ways to satisfy B2 of the companion blockers doc
— (a) an external corpus, or (b) a pilot-derived baseline admitted with a
dependence argument attached — the second, taken with its conditions.

Companion to `2026-08-31-a8-registration-blockers.md`, which states B1–B7. B1
and B6 are discharged (the α contradiction, #2041/#2049). This adjudicates the
three that remained, with a seven-leg panel and the measurements it prompted.

---

## B4 — DISSOLVED. Two quantities were sharing one name.

`check_g3(rows, A8_CONSTANTS)` reads the dict key `A8_CONSTANTS["b_worlds"]`
and raises `KeyError('b_worlds')`, while the module constant `B_WORLDS = None`
in `a8_constants.py` declares "no B is registrable". Both are correct, about
**different quantities**:

| | what it is | registrable? |
|---|---|---|
| B-as-power-parameter | the world count that would make the identified width fit the budget | **No.** The width equals total contrast-stream missingness and carries no sample-size term. |
| B-as-collection-floor | the design commitment "we will collect N worlds", checked by `len(worlds) >= floor` | **Yes, trivially.** It is a promise about conduct, not an inference. |

Verified independent, so binding a collection floor cannot touch the bias
bound: `b_worlds` is referenced by **neither** `identified_width_exceeds_budget`
**nor** `a8_bias_gate` (grep on this tree; re-check before binding).

**What it needs (panel, unanimous):** do NOT simply register `b_worlds: 192`.
That preserves the conflation at the naming layer, which is where conflations
live. Rename at the same time — `collection_floor_worlds` for the commitment,
keeping `B_WORLDS = None` as the power statement, with each carrying the
sentence that says which question it answers.

---

## B3 — DETACHES FROM B2. It does not need a point rate.

I claimed B3 inherits B2's contamination, because a power analysis needs an
assumed rate and the only rate available is the burned one. **That was wrong,
and my supporting table was worse than wrong — it was undefined.**

### The table I produced could not be interpreted

It varied the assumed rate `p` (which sets the binomial SE) while holding the
true shift at 0. But if `p` is the true f-rate and the baseline stays 0.0216,
the shift is `p − 0.0216`, not 0. Under that natural reading:

```
p = 0.20 : my table reported power 0.7451
           honouring the implied shift gives 0.000000
```

It only cohered under an assumption I never stated — that the baseline is
re-registered at `p`. A registration cannot carry a power table whose author has
not defined its terms.

### The discharge that works

State the co-justification over a **region** rather than a point:

*Candidate registration text — not in force:*

> α = 0.10 and band = 0.020 are co-justified: the band exceeds 4× the design SE
> for any f-rate in [0.005, 0.10], and the zero-shift TOST pass probability
> (definition below) exceeds 0.98 throughout the plausible region.

Measured. The last column is the repo's own gate function,
`a8_gate.equivalence_pass_probability(delta=0.020, se=SE(p), true_shift=0.0,
z=1.6449)` — the two-one-sided-tests pass probability: pass ⇔ the whole 90 %
CI lies inside baseline ± 0.020. Three assumptions are built in, and each is a
choice, not a fact:

- `z = 1.645` ⇒ α = 0.10 two-sided. The function's own default is 1.96; the
  registered `alpha_pass = 0.10` is what puts 1.645 here.
- `true_shift = 0` ⇒ the baseline equals the truth. That is the **peak** of
  the TOST operating curve (`operating_curve`'s docstring in the same module
  says so), so every number in the column is an *upper bound* on pass
  probability, not an estimate of it — and "baseline = truth" is exactly what
  B2 leaves open.
- `SE(p) = sqrt(p(1−p)/(20·192))` treats the 20 repeats within each of the 192
  worlds as iid Bernoulli — a stated assumption. Within-world correlation ρ
  inflates the SE by `sqrt(1 + 19ρ)`; the 4.13 margin at p = 0.10 falls below
  4× at ρ ≈ 0.0035. The one piece of evidence against clustering at that rate
  is that the corpus SE at p ≈ 0.0216 (0.002247) sits *below* the analytic
  0.002346, not above it.

```
      p          SE   band/SE   TOST pass (α=.10, shift 0)
 0.0050    0.001138     17.57       1.000000
 0.0216    0.002346      8.53       1.000000
 0.0500    0.003517      5.69       0.999947
 0.1000    0.004841      4.13       0.987093
```

This needs no burned point estimate. The 0.0216 row is illustration only — it
is where the burned corpus happens to sit; the load-bearing figure is the
infimum over the region, 0.987 at p = 0.10. The design SE is *predicted*
analytically (0.002346) and merely corroborated by the corpus (0.002247:
corpus-derived figure carried from the 2026-09-01 session; producer not
committed — re-derive under B7 before any registration use), so the analytic
value is the load-bearing one.

The region's upper end is evidence-bounded, its lower end is a design floor:
run-4's 0/33 gives a rule-of-three upper bound of 9.1%, and
`P(0 of 33 | p=0.20) = 0.8³³ = 6.3e-4`; 0.10 is a conservative envelope above
that 9.1% bound. The 0.005 floor is asserted, not measured — but it is the
harmless direction: SE falls as p → 0, so the infimum of the column sits at the
upper end and nothing below 0.005 can lower it. My earlier claim that 0/33
"carries no information" was overstated — it cannot anchor a point baseline,
but it decisively rules out the high rates.

---

## B2 — NOT dissolved. Conditional-(b) is available, and it is not free.

`f_baseline_rate = 0.0216` is `83/3840` of the burned corpus, so G2 compares
that corpus against itself.

### The tautology is sharper than reported

The observed pass margin is **equal, at the precision the margin is reported,
to the rounding error of the stored constant**:

```
83/3840        = 0.0216145833
stored         = 0.0216
rounding error = 0.0000145833
observed G2 pass margin = 0.000015
```

G2-as-instantiated is a checksum of a rounded number against itself. Whatever
else is decided, that gate must not survive into A8 unchanged.

### No external corpus exists

```
data/research/rsi_run4/corpus.jsonl     33 rows, schema v1, f_ineligible=0
data/research/rsi_run3/corpus.jsonl     ABSENT
data/research/rsi_run4_a7/corpus.jsonl  the burned corpus
```

### The right question, and the measurements it yields

The panel dissolved "does selecting on one statistic burn the whole corpus?" —
it is not philosophical. **Selection burns the dependence graph of the selection
event**, so the question is what is in that graph. Two channels:

**Channel (i) — direct input dependence. CLOSED by inspection.** The selection
objective is the sharp bias bound, and `a8_bias_gate` defines
`_CONTRAST = ("a_own", "a_null")` with `"f"` appearing **zero** times. The grid
never consumed an f-stream statistic.

**Channel (ii) — within-world cross-stream dependence. MEASURED (pilot,
n = 192 worlds) — small: within ~1.3 SE of zero.** The streams share worlds, so
conditioning on an a-stream outcome could move f through the world's latent
properties. Over all 192 worlds:

```
corr(f, a_own)     = -0.0522     95% CI [-0.192, +0.090]
corr(f, a_null)    = +0.0953     95% CI [-0.047, +0.234]
corr(a_own, a_null)= +0.1714     95% CI [+0.031, +0.306]   <- the paired contrast streams, for scale

SE(r) ≈ 1/sqrt(n−3) = 0.073 at n = 192; CIs are Fisher-z, ±1.96·0.073 on the
z scale, back-transformed.
```

The f-to-a coupling is near zero and materially below the a-to-a coupling —
but both f-to-a intervals contain zero *and* contain values of the a-to-a size,
so "small" is the pilot's best estimate, not an established bound. The
correlation method is carried from the 2026-09-01 measurement and must be
re-derived under B7 with the method stated (which per-world statistics, which
rows, Pearson or rank). And because these three numbers are now published,
requirement 2 below cannot mean "pre-commit before looking" in the plain sense:
the pre-committed rule must say how these already-seen values may be used.

### What B2 still needs

Channel closure is evidence, not a discharge. Per the panel, conditional-(b)
additionally requires:

1. **Publish the input manifest** — the grid objective and each cell's score, as
   a registration appendix, so channel (i) is auditable rather than asserted.
2. **Pre-commit the decision rule** before looking again, so the correlation
   result cannot be re-read after the fact.
3. **Disclose** that the baseline is pilot-derived with the dependence argument
   attached, rather than presenting it as external.

If any of those is unattractive, the honest alternatives remain a dedicated
calibration run, or dropping G2 from the registration. What is NOT available is
unconditional-(b): "the grid didn't select on f" alone does not establish
independence.

---

## Standing

| | state |
|---|---|
| **B1** parameters bind | discharged (#2049) |
| **B2** external baseline | **open** — conditional-(b) available; needs manifest + pre-commitment + disclosure |
| **B3** α/band co-justified | **dischargeable** via the region statement — independent of B2's *point estimate*; still conditional on B2's *baseline provenance* (the column assumes baseline = truth, which is what B2 leaves open) |
| **B4** unregistrable quantity | **dissolved** — split the name; the next registration may then bind `collection_floor_worlds` |
| **B5** no gate PASS while void | holding (integrity runner, #2047/#2048) |
| **B6** errata not edits | discharged (#2049 amended no signed value) |
| **B7** measurements re-derivable | discharged (`scripts/rsi_a8_recompute.py`) |
