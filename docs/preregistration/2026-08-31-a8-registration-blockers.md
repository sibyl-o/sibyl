# A8 re-registration — BLOCKERS

**Status:** BINDING ON THE NEXT REGISTRATION. This is not itself a
pre-registration and licenses no collection run.

**Date:** 2026-08-31

A registration that does not clear every blocker below must not be signed.

## Why this document exists

Issue #2041 catalogued a set of defects in the 2026-08-27 A8 registration. Each
was found by reading code rather than by any check, and each was survivable only
because nothing consumed it. The pattern underneath them is one thing:

> **A registered value that nothing reads is indistinguishable from a registered
> value that is wrong.**

Code guards catch instances. These blockers are meant to catch the class, at the
moment a registration is signed, because that is the only point where the cost
of getting it right is low.

Every blocker below is stated as a property the *registration* must have, with
the concrete defect it exists to prevent. They are ordered by how badly the
corresponding defect misled us.

---

## B1 — Every registered parameter must BIND by construction

**Requirement.** For each parameter in the registration, name the consumer that
reads it, and demonstrate — by mutation, not by inspection — that changing the
registered value changes the computed result. A parameter with no such
demonstration is not registered; it is decoration, and must be deleted from the
registration rather than left in it.

**The defect this prevents (#2031).** `bootstrap_seed` and `bootstrap_draws`
were written into the registration precisely so they would bind the analysis,
and `check_g1_bias` read neither — it took both from its own keyword defaults.
Editing the registration moved no number. The values were correct only by
coincidence, being equal to the defaults, and the coincidence hid the defect for
the life of the document.

**Test of the requirement.** Force the registration and the code to disagree.
If the result does not move, the parameter does not bind. Note this must be done
per parameter: a combined mutation passes when only one of two parameters binds,
and passes even under a transposition — both were live in the first fix for
#2031 and were caught only by mutating each key alone.

**Watch for the relocation.** The first #2031 fix replaced the shadowing
defaults with module-level fallbacks of the same values. With the keys dropped
from the registration, production resolved to those fallbacks, the sealed corpus
returned an identical bound to nine decimals, and the new binding tests still
passed because they injected the keys. Correct by coincidence, watched by
nothing — the same defect, one level down. A missing registered parameter must
be a loud failure, never a fallback.

---

## B2 — A baseline must not be derived from the corpus it will be tested against

**Requirement.** Every reference value the registration declares — baseline
rates, expected locations, anchors — must state its provenance, and that
provenance must be a corpus **other than** the one the check will run on. A
baseline computed on the test corpus must be labelled as calibration, and any
check against it must be labelled as having no evidentiary value on that corpus.

**The defect this prevents.** `f_baseline_rate = 0.0216` is `83/3840` — the
f-stream row count of the sealed corpus itself. G2 compares that corpus's
observed rate (0.021615) against it, inside a ±0.02 band. The difference is
0.000015. G2 cannot fail there; the expected value is a statistic of the data
under test. That is not a weak check, it is definitionally not a check.

---

## B3 — α and the equivalence band must be co-justified by a power analysis

**Requirement.** The registration must derive its critical value and its margin
together, and must state the pass probability of a defect-free corpus under
them. A pair whose power is below `MIN_PASS_PROBABILITY` must not be signed.

**The defect this prevents.** Two signed A8 parameter sets were voided for
insufficient power — 0.1% and 18.8% against a required 85%. Both were signed
before anyone computed what they would do to a clean corpus. The predecessor
gate was thrown out for false-failing 37% of the time; the replacement, as
signed, false-failed 81%. Same defect, three occurrences.

**Related, and unresolved:** `alpha_pass = 0.10` is registered while the code
runs α = 0.05. The registration's value gives z=1.645 (narrower CI, *easier* to
pass an equivalence test); the code's gives z=1.960. The code is stricter than
the document. Do not "fix" this by reading the registered value — that appeals
to the authority of a registration that failed power. Decide α as part of B3,
in the next registration, and delete this note when it is decided.

---

## B4 — A quantity that cannot be registered must not be required

**Requirement.** If a check depends on a parameter the registration cannot
supply, either the check does not ship or the parameter is derived from
something that can be registered. A check that raises on its own registration is
not a check.

**The defect this prevents.** `check_g3`'s first sub-check compares the world
count against a registered floor `b_worlds`. No B is registrable for A8: the
identified width equals total contrast-stream missingness and carries no
sample-size term, so `B_WORLDS = None` and the key is deliberately absent from
`A8_CONSTANTS`. `check_g3(rows, A8_CONSTANTS)` therefore raises
`KeyError('b_worlds')` — it cannot run against the registration it was written
for. Supplying the observed 192 after the fact would reintroduce B2.

---

## B5 — Nothing may print a gate PASS while the instrument is disqualified

**Requirement.** While a registration is VOID, or the corpus is disqualified on
identification, or the corpus is burned for confirmatory use, no artifact may
emit a gate verdict. Integrity and provenance checks are permitted and
encouraged, and must use vocabulary that cannot be mistaken for a gate result.

**The defect this prevents.** The A8 corpus is disqualified on identification —
sharp bound 0.221116 against a budget of 0.004931, 44.84x over, and the width is
a logical bound no sample size reduces. Four of `check_g3`'s sub-checks pass
freely on that corpus. Shipping them as gate results would print PASSes beside
DISQUALIFIED and dilute it. The failure mode is not a wrong number; it is
**parallel green metrics**.

---

## B6 — The registration must be amended by erratum, never by edit

**Requirement.** A signed registration is an append-only record. Discrepancies
between it and the code are resolved by adding an erratum that states both
values and which one ran, never by editing the signed value to match the code or
deleting the key.

**The defect this prevents.** The tempting "fix" for `alpha_pass` is to delete
the registered key, which would destroy the discrepancy record that #2041 exists
to preserve. Voided registrations get errata, not edits. A related instance
already happened and was caught: `SHARP_BOUND_MEASURED` was silently left at a
stale value while the document that quoted it carried the correction — code and
record disagreed for three days, in the optimistic direction, about the one
number that says whether the experiment can run (#2024).

---

## B7 — A recorded measurement must be re-derivable from the code that produced it

**Requirement.** Every measured constant in the registration must be
reproducible by a committed script, run against a hash-verified corpus, that
exits nonzero while the record and the recomputation disagree.

**The defect this prevents (#2024).** `SHARP_BOUND_MEASURED` was recorded as
0.176673 / 35.8x while the corrected pre-registration said 0.22112 / 44.8x. It
had been computed by a version that silently dropped the seven worlds whose
contrast stream is wholly unscored — the most censored worlds in the corpus — so
it made the corpus look less censored than it is. The code was fixed; the
constant was not recomputed. `scripts/rsi_a8_recompute.py` now discharges this
blocker for the bias bound.

---

## Checklist for the next signature

- [ ] **B1** every registered parameter has a named consumer and a per-parameter
      mutation demonstration; no fallbacks for missing registered values
- [ ] **B2** every baseline states its provenance, and none is derived from the
      corpus it is tested against
- [ ] **B3** α and band co-derived, with the defect-free pass probability stated
      and at or above the registered minimum
- [ ] **B4** no check depends on a quantity the registration cannot supply
- [ ] **B5** no gate verdict is emitted while VOID / disqualified / burned
- [ ] **B6** discrepancies recorded as errata; no signed value edited or deleted
- [ ] **B7** every measured constant re-derivable by a committed script against
      a hash-verified corpus, failing loudly on drift

## See also

`2026-08-30-a8-path-forward.md` (what the sealed corpus can and cannot be used
for), `2026-08-27-a8-regate-preregistration.md` (VOID — the document these
blockers are drawn from), issues #2024, #2031, #2041.
