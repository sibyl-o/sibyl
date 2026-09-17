# ADR-031 independence clause — premise consult, 5 legs, effort=medium

Legs: grok, gemini, glm, kimi, deepseek — all five answered. Asked to ATTACK the clause.
**All five constructed an implementation that satisfies every sentence and defeats the purpose.**
The clause was revised before landing; this records what they found.

## FOLDED — "parsed for transport" swallows the whole requirement (all 5)

> **Kimi:** That sentence constrains the *provenance of inputs*, not the *identity of the
> transformation*. A pure function of venue bytes passes its letter even when the function is the
> code under suspicion.

> **GLM:** "Transport" is undefined, and the entire settlement-semantic decode — the exact location
> of every one of the seven bugs — is smuggled inside it... This implementation is the refuted
> draft's flaw, reborn: our code compared to our own parser, one function call deeper.

Kimi's compliant-but-circular implementation: `venue_outcome = OutcomeCodec.parse(raw).result`,
where `OutcomeCodec` is the production settlement parser. Venue-sourced, at settlement time, raw
blob retained, no forbidden input — and both columns are outputs of the same wrong function.

**Fix landed:** the decode path shares no code with the settle path; the stored value is the
venue's own field, untransformed.

## FOLDED — the clause governs FIELDS, not ATTACHMENT (Gemini, Grok, Kimi)

> **Gemini:** the *routing/join key* used to fetch it is poisoned, meaning you just perfectly
> recorded the external truth of the wrong event.

> **Kimi:** Book the away leg to the home ticker and we capture the venue's genuine, immaculate
> record for the wrong market — which then agrees with our wrong scoring, because both were keyed
> off the same wrong mapping. The clause governs fields, not attachment.

**Fix landed:** the join key is part of the claim; record the venue's own identifier as returned;
unconfirmable attachment is unverifiable, not verified.

## FOLDED — the forbidden-source list was not exhaustive (all 5, different fifths)

- **GLM:** our internal **ticker→event resolution table** — "the most seductive member of that
  class, because it feels like neutral infrastructure", and *the artifact that was wrong in the
  letter-direction bug*.
- **Kimi:** the **settlement feed mapping** — vendor series, release vintage, observation window —
  *the artifact that was wrong in the monthly-vs-annual CPI bug*.
- **DeepSeek:** the contract's last traded price / terminal book (`settled = last_price > 0.5`).
- **Kimi (runner-up):** our own ledger cash movement.
- **Gemini:** the ticker string itself.

**Fix landed:** all named, plus the general rule the list approximates — *no code or table of ours
may stand between the venue's bytes and the stored column.*

## FOLDED — a green check is not evidence until the disagreement region is sampled (Kimi, GLM)

The single most valuable observation in the round:

> **Kimi:** a home/away transposition disagrees with the venue on essentially *every* settlement —
> it is the loudest possible failure... The class they will fail to guard against is
> **low-disagreement-probability definitional errors**: wrong station (nearby, correlated
> readings), wrong vintage (revised vs first print differs by basis points), interval-vs-bound on
> mid-ladder strikes, letter-semantics that agree except on edge prints. For these,
> `P(our outcome != venue outcome | bug present) ~ 0` on any given settlement... **Six months of
> green checks against such a bug carry almost no evidential weight.**

> **GLM:** [the away-team example] teaches the reader to look everywhere except at [the
> self-consistent interpretation errors].

**Fix landed:** a new section requiring checks to report the size and composition of the sample
that *could* have produced a mismatch; a domain whose disagreement region has never been sampled
is INSUFFICIENT, however long it has been green.

## FOLDED — green-report decay is the likely death (all 5)

> **Kimi:** Fetches start failing intermittently... failures become nulls, the comparison runs on
> an inner join, and the dashboard reports "mismatches: 0" because it never tracked "expected
> records: N, present: N-k"... The system cannot distinguish "no mismatches" from "no data."

> **GLM:** In an append-only ledger where quarantine is read-side only, **absence of a row is not
> an error**; nothing alerts... a shrinking, survivorship-biased subset.

**Fix landed:** expected-vs-present counts in every run; a missing determination for a settled
contract is a FAILURE, not an excluded row; no comparison may be an inner join.

Also recorded as an open limit (Kimi): the watchdog's expectation set derives from our own contract
table, so a contract misparsed into invisibility never raises a missing-record alarm.

## NOTED, not folded — the unanswerable population

All five converge: contracts settled before the capture path existed cannot be adjudicated at all,
because Kalshi evicts settled markets after ~2-3 months and any reconstruction runs through the
parser under suspicion. Their unanimous prescription — mark unverifiable, never backfill and label
it venue-sourced, write the cutoff date into the ADR — matches what the ADR already says about
unrecoverable history. Worth making the cutoff an explicit dated statement when the capture path
ships.
