# Amendment 02 to the 2026-08-19 Decision Protocol

**Date:** 2026-07-31
**Amends:** `docs/preregistration/2026-08-19-decision-protocol.md` (frozen 2026-07-09)
**Supersedes nothing.** Amendment 01 (same date) stands.
**Status:** filed BEFORE the look. No look has been run; no outcome observed.
**Subject:** which `strategy_trials` value governs Gate 2 — and a standing rule
for resolving protocol ambiguity discovered by the operator.

---

## 1. The ambiguity

The frozen protocol contains both of these, in the same paragraph:

> (a) "Frozen for look 1: options family m = 11; benchmarks m = 3; global
> `strategy_trials` = 12."

> (b) "DSR at any look uses the `strategy_trials` count **as of that look
> date** — a registration after look 1 raises the count for subsequent looks;
> it is never applied retroactively."

At freeze time the table held exactly 12 rows (options 11 + futures 1), so (a)
was a true snapshot on 2026-07-09. Afterwards the `rstrat` family was seeded:
63 rows, of which 23 were test fabrications now quarantined per amendment 01.
The live non-quarantined count is **52** = 11 options + 1 futures + 40 rstrat.

`scripts/generate_decision_look.py` defaults `n_trials` to the live count when
`--n-trials` is not passed, and no documented invocation passes 12. So on
defaults the look would have used 52 against a protocol naming 12 — silently,
since the look prints its `n_trials` but nothing compared it to the frozen
value.

## 2. Resolution: 52 governs

**Gate 2 at every look uses the live, non-quarantined `strategy_trials` count as
of that look date.** For look 1 that is 52.

Three independent lines converge, which is why this is not a judgement call:

1. **The frozen text defines a moving quantity.** Sentence (b) says "at any
   look", unrestricted; its post-look-1 clause illustrates the rule rather than
   carving look 1 out of it. Honoring (b) *is* obeying the freeze. Sentence (a)
   still does real work — it fixes look 1's test set at m=11/m=3, so no twelfth
   options sleeve can join look 1.
2. **Amendment 01's own doctrine, applied symmetrically.** That amendment held
   that running a knowingly-wrong statistic is dishonest *regardless of which
   direction it errs*. On 2026-08-19, `n_trials = 12` asserts "12 strategies
   were tried before this decision." Forty were. That is a known-false input,
   false in the direction that flatters the system.
3. **The anti-gaming test.** Frozen-numeral semantics would let an operator
   register 12, freeze, run ten thousand strategies, and still look at 12. A
   reading that rewards post-freeze searching cannot be the integrity-preserving
   one.

**Direction disclosure.** 52 is the HARDER bar (the DSR deflator grows with the
trial count), so this resolution moves against the operator's interest. It is
disclosed for symmetry with amendment 01, which disclosed a correction that
moved *toward* it.

**Magnitude, honestly.** The deflator enters via the expected maximum of N
standard normals (~√(2·ln N)), so the hurdle moves far less than the count
ratio suggests: `sr_zero` 2.370 at n=40 vs 2.531 at n=52-63 — single-digit
percent, not the 4× the raw numbers imply. Both values are far below
`DSR_TRIALS_CAP = 500`, so neither is clamped.

## 3. Standing rule (the part that binds beyond this ambiguity)

> **Where this protocol admits two defensible readings that differ in gate
> strictness, the reading LESS FAVOURABLE TO GO governs — "favourable to GO"
> assessed ex ante from the mathematics, never from an observed result. Adopting
> a contestable reading WITHOUT filing is itself a violation. This applies
> however the ambiguity surfaces and whoever surfaces it. It is filed as a
> numbered amendment, with reasoning, before the affected look is run.**

**Why every clause is worded that way — the first draft failed on two of them.**

- *"admits two defensible readings"*, not *"discovered by the operator"*. The
  original trigger was an unverifiable mental event: an operator who adopts the
  convenient reading without ever consciously "discovering" the ambiguity never
  trips the rule, and nobody can prove they should have. The trigger is now a
  property of the TEXT, which is checkable, and adopting a contestable reading
  silently is the violation.
- *"less favourable to GO, assessed ex ante from the mathematics"*, not
  *"against the operator's preferred outcome"*. A preference is a mental state:
  *"I had no preference; I sincerely believed 12 was correct"* is unfalsifiable
  and therefore useless as a rule. Favourability-to-GO is an objective property
  of the two readings, computable before any result exists — exactly as this
  amendment did with the `sr_zero` calculation in §2.
- *"however the ambiguity surfaces and whoever surfaces it"*. The original
  exempted ambiguities spotted by anyone other than the operator, which is
  backwards: an ambiguity found by a reviewer deserves the same resolution.

**When strictness cannot be ordered.** A future ambiguity — a look date, a
family composition — may have readings that differ in outcome with no clean
strictness ranking, leaving the rule silent exactly when invoked. Fallback:
where favourability-to-GO cannot be ordered ex ante, the look is **postponed**
and the ambiguity resolved in writing before it runs. Silence is not consent to
the convenient reading.

Deliberately "less favourable to GO" rather than "always the stricter reading":
the strict reading is not automatically the correct one, and a blanket
strictness ratchet would eventually make gates unpassable for reasons unrelated
to evidence. What must be removed is the *discretion of the interested party*,
not the possibility of a correct lenient reading.

**Escape valve, so the ratchet cannot corrupt the statistics.** This rule
governs **interpretation only**. If a strict reading turns out to be genuinely
wrong rather than merely strict, the remedy is a **prospective design amendment
argued while blind** — never interpretive relief claimed in the moment.

**A live example of that valve, recorded now so it is not re-litigated later.**
There is a real statistical argument for a *family-wise* deflator: the 11
options sleeves were selected before `rstrat` existed, so trials registered
afterwards arguably cannot inflate *their* selection bias, and a global count
over-corrects them. That argument is legitimate — and it is a **redesign**, not
an interpretation, because this protocol unambiguously specifies a global
counter. It therefore may not be adopted by the operator now, via a reading
that happens to ease the bar. If it is to be adopted at all, it goes through a
prospective amendment on its own merits.

## 4. Implementation

The look must not depend on a default that happens to be right:

- **The invocation pins the value explicitly** (`--n-trials 52` for look 1). A
  value chosen by a default cites no rule; had the default been the frozen 12,
  it would have been accepted just as silently in the other direction.
- **`generate_decision_look.py` hard-fails on mismatch** between the value
  passed and a runtime recount of the live non-quarantined registry, rather
  than trusting either. An integrity control that can deviate silently is not
  a control.
- **The emitted artifact records all three numbers** — `governing`,
  `count_at_freeze` (12, with its `as_of`), `live_non_quarantined` — plus the
  governing rule, so a reviewer of `decision_look_<date>.json` can check the
  arithmetic without being on the box.

### 4a. An unreadable registry POSTPONES the look; it never proceeds on a pin

If the registry cannot be read at look time, the governing value is
**definitionally unknown** — pin or no pin. A typed integer is a *comparison
device*, never an alternate source of truth, so a run that cannot recount must
not proceed.

> **If `strategy_trials` is unreadable when a look of record is run, the look is
> POSTPONED. It is re-run when the registry is readable; the count is taken as
> of the postponed look's own date, and that run is the look of record. A
> postponement is recorded in the campaign log with the reason.**

The first draft of this amendment failed exactly here, and the asymmetry gave it
away: *unpinned + unreadable* returned an error, while *pinned + unreadable*
emitted a warning and proceeded. That is only coherent if a pin can substitute
for the registry — which §2 denies.

**The postponement clause is not a nicety.** A hard-fail with no pre-committed
fallback creates same-day pressure to bypass the control, and a control that
cannot fail gracefully is a control that gets disabled. Committing the
alternative now, while blind, is what makes the fail-closed behaviour survivable.

Dry-runs are exempt and must be distinguishable from a look of record: they are
invoked with `--dry-run`, write `decision_look_<date>.dryrun.json`, and carry
`status: "dry_run"`.

### 4b. Only a VERIFIED artifact may be read as a look of record

Recording provenance is not enough on its own — nothing was bound to check it,
and `live_non_quarantined: null` is ambiguous (unreadable? not applicable? old
schema?). So the artifact carries a required, never-null `status`, and:

> **Gate 2 may only be evaluated from an artifact whose `status` is
> `verified_pinned`. An artifact with any other status — `verified_unpinned` or
> `dry_run` — is a diagnostic, never a look of record. The existence of an
> artifact for a date is NOT itself evidence that a look of record was run for
> that date.**

Three statuses, not four. A draft of this clause also listed `unverified`, but
§4a returns before any non-dry-run run with an unreadable registry can reach the
artifact, so no code path can produce it — a truth-table walk confirmed it
unreachable. Enumerating a state the system cannot enter is not harmless
forward-compatibility: it advertises a case as handled, so a reader trusts a
branch that was never exercised. The code now asserts the invariant instead, and
this clause lists only what can actually be written.

That last sentence matters because a hard-fail leaves any earlier same-date
artifact in place: "an artifact exists" must never be mistaken for "the look
ran". A field without a consumer rule is decoration; a consumer rule without a
field is unenforceable. Both, or neither.

## 5. What this does not change

Hypotheses, families, gate thresholds, verdict branches, the evaluability
floor, the no-slicing rule, and the look date are all untouched. This amendment
resolves an internal contradiction in the protocol's own text and records a
rule for resolving the next one; it does not relax or tighten any gate beyond
what the frozen text already required.

---

*Filed 2026-07-31, before any 2026-08-19 look output existed. Operator
sign-off recorded same day.*
