# ADR-031 review — adjudication

`panel_review`, 7 legs, `reasoning_effort=high`. Raw: `panel_raw_adr031_review.md` (695 lines,
persisted before reading, per standing rule). Asked to REFUTE, with an explicit instruction not to
treat the prior consult as authority.

**Verdict accepted.** Grok: *"This ADR does not close the class it was written for. It ranks
checks, then specifies them so the ranking cannot do the work. Several acceptance lines train an
implementer to reproduce the failure mode the decision text just warned about."* OpenAI:
*"the executable plan can produce green checks while the system still trades the wrong event."*

## FOLDED — CRITICAL: Plan 1.1 contradicted the quarantine rule (Gemini + Grok, independently)

The document said checks must read **with flagged rows visible**, and its plan said the check
*"passes after … the contaminated rows are quarantined."* Both sentences, one document.

Gemini traced the operator artifact, which is the part that matters: to satisfy the acceptance
criterion an implementer writes `WHERE NOT COALESCE(quarantined, FALSE)` into the check, reports
done, and has built *"the exact anti-pattern the ADR warns against: a check that goes green by
erasing its own evidence."*

Fixed: acceptance is now (i) fail while flagged rows remain inconsistent with the independent
determination, (ii) explicit rebuild of the realize leg, (iii) pass only on the rebuilt realize.
Quarantined-but-not-rebuilt is FAIL or INSUFFICIENT, never PASS.

## FOLDED — CRITICAL: Form 2 claimed identity and compared metadata (Grok)

> Those venue fields are **contract spec**, not determination. None of them is vintage. None is
> the observation. None is the venue's settled YES/NO. The one numbered acceptance is a
> parser-regression on two metadata strings for one ticker.

Correct and severe: as specified it goes green the moment the parser copies `strike_type` off the
wire while the realize join is still the wrong series. Rewritten — spec fields are a precondition;
identity is the determination.

## FOLDED — HIGH: the anchoring precondition was declared, never implemented (Grok)

*"Every form below is void without this"* — and then five scripts, none of which splits the
pricing parser from the realize leg. By the ADR's own rule an operator could ship all of them and
have every form void.

This produced the single biggest change: **the independent determination writer is now Phase 1.0**,
a deliverable rather than a caveat, and no script is done until it reads that column. It also
resolves the API-retention problem — capture the determination at settlement time while the venue
still serves it, rather than trying to re-identify history that has rotated out.

## FOLDED — HIGH: incomplete ladders make 1.1's "must fail today" the wrong test (Grok)

"Settled YES sums to 1" is false as a ledger query whenever we did not trade every rung — 554
rows over 125 contracts. It would have failed today for **missing rungs**, not geometry, and the
obvious fix (restrict to complete ladders) would then pass with the geometry bug intact. Now:
venue-complete rung set keyed from the venue, missing rungs → INSUFFICIENT, and no domain
sign-off authority.

## FOLDED — HIGH/MEDIUM: branch fixtures as specified did not exercise branches (Grok)

A committed `rules_primary` string asserts a clause exists; it never runs the scorer's fallback
path, so the ice-storm case ships anyway. Now: synthetic observation + expected venue action,
through the scorer, per branch.

## FOLDED — MEDIUM: calibration and recon acceptance were goldens, not forms (Grok)

"Flags MLB today" is a snapshot, not a band; the #2210 replay alone is a golden. Both demoted to
smoke tests, with the real acceptance being venue-anchored realize.

## FOLDED — MEDIUM: doctor's column would have been file-existence (Grok)

Now defined as independent-realize coverage and freshness.

## FOLDED — HIGH: a defect class that passes all four forms AND the fixtures (Gemini)

The venue settles on the **initial release** of an exogenous statistic; our pricing feed pulls the
**revised** release of the same statistic. Reconciliation passes (we settle on venue payouts),
determination agreement passes (`rules_primary` says "BLS CPI", the parser read "BLS CPI"),
calibration cannot resolve it at 12 prints/year, the partition holds over the wrong vintage, and
the fixture pinned the matching string. The parser read the venue's intent correctly; the data
source behind the prediction pulled a physically different reality.

Recorded as an open gap. Closing it needs an assertion against the **exogenous feed itself** —
a different anchor from anything in this ADR, and not yet designed.

## PARTIALLY FOLDED — retention vs the drift timer (Gemini + Grok)

Both noted a canonical ticker pinned in CI cannot be re-fetched after ~90 days, so the timer is
permanently UNKNOWN or silently reads a cassette as the venue. Gemini's fix — sample *currently
active* contracts against the pinned schema rather than polling an expiring ticker — is right and
is implied by the determination-at-settlement design. Stated in the ADR; the timer's sampling
strategy is left to implementation rather than over-specified here.

## NOT FOLDED

Mistral's leg was again thin and partly wrong. Third weak showing this week; noted, not acted on.
