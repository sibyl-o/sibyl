# Why the endpoint was underpowered, and what a redesign would actually buy

> ## ⚠ AMENDED 2026-08-28 AFTER PANEL REVIEW — TWO HEADLINE CLAIMS WITHDRAWN
>
> **The §3 projection is INVALID.** Four legs, convergent. The observed
> per-pair variance 0.21351 is `τ² + σ²/S_xx` — it contains RANDOM-SLOPE
> heterogeneity between trajectories, which does NOT shrink with T. Scaling the
> whole quantity by S_xx ratios treats τ² as residual noise dying like T³.
>
> Worse, the decomposition **cannot be done from this data at all**: at T=2 the
> residual degrees of freedom are T−2 = 0, so τ² and σ² are not separately
> identifiable. The figures "T=6 → 6 pairs → 2,160 calls" are **withdrawn**.
> They were optimistic in exactly the direction I was warned to distrust.
>
> **The §5 claim is CONFOUNDED.** "The frozen arm improves faster" does not
> survive three objections:
> 1. **Ceiling, on the scale I called unbounded.** Observed scores top out at
>    +0.003, so `mean S` is effectively bounded near zero. Adaptive sits at
>    −0.034 and frozen at −0.080, so adaptive has *less headroom* — which
>    manufactures a narrowing gap without any RSI content.
> 2. **DiD cancels a level shift, not a slope interaction.** If block-1 worlds
>    are easier AND easier worlds improve faster, that survives the difference.
> 3. **The two endpoints disagree in SIGN.** On pass_fraction the gap WIDENS
>    (+0.09716/block); on mean S it NARROWS (−0.01369). I reported the
>    narrowing as the finding without reconciling it against the widening. The
>    contradiction is itself the diagnostic, and it points at ceiling effects.
>
> **§1 stands, with its cause restated.** The endpoint IS underpowered and A6's
> terminal IS reproduced. But the cause is not "leverage is low" in the
> abstract — it is that **a two-point slope has zero residual degrees of
> freedom**, so trajectory-level slope heterogeneity cannot be separated from
> noise and no projection to larger T is possible.
>
> ## REVISED RECOMMENDATION: a T=4 PILOT, not a T=6 confirmatory run
>
> T=4 is the smallest design with residual df (2 per trajectory), so it is the
> smallest design that **identifies σ² separately from τ²**. Only after that
> decomposition can any larger T be projected honestly. The pilot should also
> test the saturation claim directly — does the pass_fraction gap decelerate? —
> and use the mean-S slope as primary with pass_fraction demoted to secondary
> under a pre-specified ceiling rule.
>
> **Nobody on the panel would commission T=6/m=20/N=35.** Neither would I now.


**2026-08-28. Measured on the sealed A7 corpus. Zero model calls.**

A6 terminated on `pass_fraction_endpoint_inviable_at_feasible_scale`. This
works out *why*, whether it is fixable, and what a fixed design would measure.
The short answer: the power failure is an allocation error and is cheaply
fixable — and fixing it would most likely establish a **negative** result.

---

## 1. The endpoint is a slope, and the design supplied two points

`runner.py:492` — the endpoint is a difference of OLS slopes:

```python
slope_a = _ols_slope([b.pass_fraction for b in a_blocks])
slope_f = _ols_slope([b.pass_fraction for b in f_blocks])
```

Measured on the corpus: **blocks per trajectory, min 1, max 2.** An OLS slope
through two points is a difference with no averaging — the maximum-variance
way to detect a trend. Leverage `S_xx = T(T²−1)/12` is **0.5** at T=2.

| endpoint | effect | SE | eff/SE | pairs @80% |
|---|---|---|---|---|
| **SLOPE of pass_fraction (registered)** | +0.09716 | 0.04716 | **2.06** | **177** |
| SLOPE of mean S | −0.01369 | 0.00317 | 4.32 | 40 |
| LEVEL of pass_fraction | +0.47946 | 0.03115 | 15.39 | 3 |
| LEVEL of mean S | +0.03885 | 0.00271 | 14.34 | 4 |

A7 supplied 96 pairs against 177 needed. **A6's terminal is independently
reproduced**, and it is a property of the design, not of the phenomenon.

## 2. Block variance does NOT scale as 1/m — measured, not assumed

An earlier pass assumed slots-per-block traded off against time points at
1/m. It does not:

    m     var(block pass_fraction)    vs m=20      1/m would predict
     4              0.13522             1.00x            5.00x
     8              0.12666             0.94x            2.50x
    20              0.12374             0.92x            1.00x

    fit:  var(m) = 0.0579/m + 0.12002      irreducible floor 0.12002

Each block draws its **own world**, so world-to-world variance dominates and
slots-per-block barely matters. Cutting m is nearly free; the leverage gain
from more blocks is close to pure.

*(Recorded because the first projection was wrong in this direction. m is
structural anyway — `cell_permutation` is a 20-element permutation — so this
changes the cost model, not the recommendation.)*

## 3. What the reallocation buys

Per-pair endpoint variance today is 0.21351; arm-slope pairing correlation is
+0.102, so pairing helps slightly.

| T | m | S_xx | per-pair var | N @80% | calls | vs A7 |
|---|---|---|---|---|---|---|
| **2** | **20** | **0.50** | 0.21351 | **178** | 21,360 | 1.85× ← today |
| 4 | 20 | 5.00 | 0.02135 | 18 | 4,320 | 0.38× |
| 6 | 20 | 17.50 | 0.00610 | 6 | 2,160 | 0.19× |

**Caveat that binds before power does:** N=6 worlds is far below the floor at
which a world-level bootstrap means anything. Inference validity, not power,
sets the real N — call it 30–40. At **T=6, m=20, N=35** the cost is ~12,600
calls, roughly A7's budget, at eff/SE ≈ 7.4 instead of 2.06.

## 4. But the registered endpoint SATURATES over that horizon

    pass_fraction   GAP  block0 +0.42973  ->  block1 +0.52689
                    81.6% of the gap is already present at block 0
                    frozen arm at 0.11642, so the maximum possible gap is 0.884
                    -> saturates in 3.7 further blocks

A six-block design on `pass_fraction` spends its last blocks **in the
ceiling**, where the linear slope it fits is mis-specified — precisely where
the extra leverage was supposed to go. **A redesign must move to an unbounded
scale**, which `mean S` is.

## 5. And on the unbounded scale, the control improves faster

    mean S    adaptive   -0.03429 -> -0.01580    (+0.01849)
              frozen     -0.08020 -> -0.04802    (+0.03218)
              GAP        +0.04591 -> +0.03222    per-block -0.01369  (4.3 sigma)

Both arms improve across the observed transition. **The frozen arm — which
receives an information-free sentinel and therefore cannot self-improve —
improves roughly twice as fast.** The adaptive advantage *narrows*.

This estimate is robust to the obvious confound: block-1 worlds being easier
is a shared shock that cancels in the arm difference. What does not cancel is
that with T=2 a sustained trend and a one-off step are observationally
identical — which is itself an argument for the redesign, not against it.

## 6. What this means for the programme

The instrument fix is real, cheap, and correct: more time points, unbounded
endpoint. But the preliminary evidence it would be powered to test is that
**self-feedback confers a large immediate level advantage (81.6% present at the
first block) and no compounding gain — with a control that improves faster.**

That is a coherent, publishable finding about recursive self-improvement. It
is not a flywheel. A redesign should be commissioned to *establish* it, not in
the expectation of overturning it.

**Procedurally this is a NEW programme.** It changes the endpoint and the
design, so it needs its own pre-registration and does not inherit the
remaining lineage under the existing stopping rule.
