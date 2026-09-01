# RSI programme — disposition consult

**Date:** 2026-08-28. Panel consult, 7 legs, framed to argue STOP at full
strength. Zero model calls beyond the consult itself.

## VERDICT: 7/7 STOP

Unanimous, and convergent on ONE argument that has nothing to do with anything
worked on for the last two days:

> **A6 already terminated the programme on a power failure at the primary
> endpoint, and no amount of bias work touches variance.**

`pass_fraction_endpoint_inviable_at_feasible_scale` says the endpoint cannot be
estimated with sufficient precision at affordable scale. Every repair since —
the cluster-aware gate, the sharp partial-identification bound, the replay
recovery, the parser defects — improves BIAS. None of it improves POWER. As
DeepSeek put it: you can reduce bias to zero and still have an interval too
wide to adjudicate the registered question.

The corollary is uncomfortable and correct: the last two days of work, all of
it sound, was **orthogonal to the thing that had already killed the programme.**

## Three substantive answers, each checked against the corpus

### The bias budget was unprincipled — in the TIGHT direction

Gemini: a budget set as a flat percentage of the observed POINT ESTIMATE is
unprincipled. Bound permissible bias against the SE of the estimate (Cochran:
bias <= 0.5*SE), or against whether it could move the CI across the relevance
threshold. Measured:

    separation                     +0.49074
    world-bootstrap SE              0.02905
    Cochran 0.5*SE budget           0.01452
    my declared 1%-of-point budget  0.00493   <- 3x TIGHTER than standard
    bound after both replays        0.04219   -> 2.9x Cochran (not 8.5x)

So the corpus is much closer than my own budget implied — and still fails.
**The rule for revisiting a declared budget: it may be replaced by a
measurement-derived standard, never by a number chosen because the data clears
it.** 2% would have cleared. That is exactly why 2% is not available.

### Abstention is a TREATMENT EFFECT, not missing data — and the data says so

Gemini's argument: an abstention is the model electing a terminal state, not an
unobserved proposal. If it were censoring, it should be stream-symmetric.
Tested:

    abstention   a_own 0.0005   a_null 0.0049      z = -3.715   ASYMMETRIC

Ten-fold, significant. `a_null` receives permuted incoherent feedback and
declines to propose ten times as often. That is the treatment acting, and
counting it as censored would ARTIFICIALLY NARROW a_null's penalty — i.e. bias
the contrast in the direction that flatters the hypothesis.

### The parse failure is NOT treatment-correlated — the worry was reasonable, the data clears it

Gemini asked whether incoherent feedback also degrades a_null's output
FORMATTING, which would make the invalid_artifact recovery differential and
invalidate yesterday's "near-ignorable" reading. Tested:

    invalid rate     a_own 0.0503   a_null 0.0510    z = -0.156   symmetric
    recoverable      a_own 0.7927   a_null 0.7959                 symmetric

No asymmetry. The recovery stands. Recorded because the check was owed
regardless of which way it came out.

## What stopping should PRODUCE

The panel is unanimous that stopping is not the same as nothing. Kimi states
the decision-theoretic core:

> *"What decision does any terminal change? If none — $0 by construction — the
> write-up is the deliverable and the optimal number of further lineages is
> zero."*

Grok identifies what the write-up is actually about:

> *"The live object is the gate stack."*

The salvageable results, in descending order of value:

1. **A methods result.** A composition gate that false-failed a clean corpus
   37% of the time and terminated an experiment; three successive replacement
   signatures at 0.1%, 18.8%, and one resting on a mechanism inferred from an
   identifier's NAME; a partial-identification construction that was not sharp;
   and a parser that discarded 82% of valid proposals over formatting. Every
   one caught by adversarial review or by re-reading source. **None by tests.**
2. **A7's +0.4959 separation as EXPLORATORY evidence** — large, stable across
   all three recovery stages, and explicitly not confirmatory.
3. **The replay technique.** Persisted generative parameters plus a
   deterministic world seed make "censored" data recoverable to bitwise
   equality. That generalises well beyond this programme.

## What is NOT authorised by this

Endpoint substitution. Grok: if `pass_fraction` is inviable, a continuous-margin
endpoint is a DIFFERENT programme — it competes with stopping on its own merits
and does not inherit the remaining lineage.

## The meta-finding, which outlives the programme

Gemini: *"Why am I relying on adversarial review instead of automated
invariants?"* Tests caught zero of three fatal flaws in two days. The
verification apparatus is the thing that failed, and it will fail the same way
on any successor programme. That is worth fixing whether or not this continues.

## Recommendation

STOP. Convert to a methods write-up. The zero-call checks Kimi lists (re-verify
A6's power inputs, restate the budget from a stated sensitivity, dry-run the
fixed parser over the persisted artifacts) are worth hours, not calls, and
would only matter if they came back adverse to stopping.

**Operator decision required. No calls either way.**
