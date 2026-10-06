# ADR-031: Assert against reality, not only against ourselves

**Status:** Accepted
**Date:** 2026-09-17
**Supersedes:** nothing. **Related:** ADR-029 (civil-day basis), ADR-030 (CLAUDE.md as pointer file), ADR-013 (canonical paper ledger)

## Context

On 2026-09-17 a whole-pipeline audit found, across **seven** subsystems, that this system
predicts and scores a different event than the venue actually settles:

| subsystem | what we compute | what the venue settles |
|---|---|---|
| weather | `B75.5` = "below 75.5°F" at a city centroid | the **interval 75–76°F** at **Chicago Midway** (`CLIMDW`), via The Weather Company |
| weather | `T` = "at or above" | a **strict** inequality whose direction is not in the letter — `T81` is "82 or above", `T74` is "73 or below" |
| MLB | away contracts scored with the **home**-win probability | the away team's outcome |
| NFL | calibrated the primary classifier | served a **different seed ensemble** |
| options | closing 100 shares 100¢ → 200¢ books **100¢** | **10,000¢** — the contract multiplier |
| economics | monthly CPI priced from **annual/revised** CPI | the original one-month release |
| economics | NO-side outcomes **inverted** the Bayesian update | the stated outcome |

`T74` and `T71` are scored as the **exact complement** of what settles, across 6,257 settled
weather rows — so the CRPS ledger has been rewarding inverted forecasters.

None of this was reachable from inside. The repository at that date carried ~500 systemd units,
dozens of CI ratchets and 34,000 tests, and **essentially no assertion that a prediction
corresponds to the settlement it will be scored against**. Every gate compared code to code:
`check_civil_day_basis.py` (do we name our calendars), `check_risk_pct_units.py` (are fractions
fractions), `audit_docs_coverage.py` (is this module mentioned), `check_migration_safety.py`
(one head). All valuable; none of them can see a wrong event.

The preceding time-basis programme (ADR-029) is the same shape one layer up. It correctly
established that "today" resolves three ways here and made every civil day name its calendar.
It asked *which day*. It never asked *which event* — and the answer to the second question was
wrong in seven places while the first was being fixed.

The defects are also silent by construction. A parser that reads `B75.5` as a bound returns a
confident `ContractMetadata`, joins cleanly, settles, and writes a scoreboard row. Nothing
errors. The only surface on which the mistake is visible is the venue's own record, which
nothing consulted.

## Decision

**Every domain that trades against an external venue carries at least one assertion whose
truth depends on the venue, not on our code.** These are first-class gates, run on a schedule
against live data, and they fail loudly.

**Ordered by what they can IDENTIFY, not by what they cost.** An external review of an earlier
draft of this ADR refuted its ordering, and the correction is the most important thing here.

### The precondition is a deliverable, not a caveat

A form only carries information if its predict leg and its realize leg are anchored
**independently**. A review of the previous draft observed that this was *declared* and then every
form was specified without it — so an operator could ship all of them and have every form void.
That is the 34,000-test situation rebuilt one layer up, and it is the failure this ADR exists to
prevent. So the precondition is now the first thing built:

**A second writer records the venue's DETERMINATION at settlement time, read from the venue and
never recomputed from anything we parsed.** Not the contract spec — the determination: the venue's
settled YES/NO, its official observation, and the vintage of the series it resolved against.

Three properties, each load-bearing:

- **Independent by DERIVATION PATH, not by file.** Living in a different module proves nothing:
  a separate file that imports the same ticker parser, reuses its geometry, or re-derives the
  outcome from our own recorded fields satisfies "different module" and fails this requirement
  completely. The test is the provenance of the value, and it has one question:

  > If our parser is wrong about what this contract settles, does this column still hold the
  > right answer?

  If the answer is no, the column is not a second record — it is the first record with a second
  name, and every check built on it compares us to us.

  The concrete failure this exists to catch: a contract pays YES when the away team wins; we
  predict the home team and also record home-wins-as-YES. Prediction, settlement code and tests
  all agree with each other and all are wrong. Only the venue's own determination exposes it.
  (Not hypothetical — #2215 found MLB away contracts scored with the home-win probability.)

  **Three ways to satisfy the words and fail the purpose.** External review of a draft that
  stopped at the paragraph above constructed all three; each is now excluded explicitly.

  1. **The transformation, not just its inputs.** A draft said the value "may be parsed for
     transport, but no field of it may be computed from our contract model, strike geometry, side
     convention, or settled outcome." That constrains the *provenance of inputs* and says nothing
     about the *identity of the function*. `venue_outcome = OutcomeCodec.parse(raw).result` is a
     pure function of venue bytes and satisfies every word — while `OutcomeCodec` is the parser
     under suspicion, so both columns are outputs of the same wrong function and agree forever.
     "Transport" is undefined and the entire settlement-semantic decode fits inside it.
     **Requirement: the decode path shares no code with the settle path.** The stored value is the
     venue's own field, untransformed; anything richer needs a second implementation that does not
     import the first.

  2. **Attachment, not just fields.** `get_settlement(contract.ticker)` sources every field from
     the venue and still answers the wrong question if our ticker mapping is wrong: we capture the
     venue's genuine, immaculate record for a different market, and it agrees with our wrong
     scoring because both were keyed off the same wrong mapping. **Requirement: the join key is
     part of the claim.** Record the venue's own identifier as the venue returns it, and treat a
     contract whose attachment cannot be independently confirmed as unverifiable rather than
     verified.

  3. **The list of forbidden sources was not exhaustive.** Beyond our contract model, strike
     geometry, side convention and settled outcome, a value must also not be computed from: **our
     ticker→event resolution table** (the artifact that was wrong in the letter-direction bug, and
     the most seductive because it looks like neutral infrastructure); **our mapping of a contract
     to a data vendor, series or release vintage** (the artifact that was wrong in the
     monthly-vs-annual CPI bug); the contract's **last traded price or terminal book**; or our own
     **ledger cash movement**. The rule the list approximates: *no code or table of ours may stand
     between the venue's bytes and the stored column.*

- **At settlement time.** Settled Kalshi markets leave the public API after ~2–3 months. Most of
  the existing ledger therefore *cannot be re-identified at all* — that history is unrecoverable
  and should be treated as such rather than checked against a source that no longer exists.
  Capture while the venue still has it; later checks replay the record. A checker that fetches at
  audit time is not a substitute: it cannot reach the window where the damage already is.
- **Append-only.** It joins the existing ledger's contract, so a later disagreement is evidence
  rather than a memory.

**Every form below names this column as its realize leg. A form that reads the parser's own
outcome is void, and a script that does not read this column is not done.**

### A green check is not evidence until the disagreement region is sampled

The away-team example above is the *loudest* possible failure: a home/away transposition disagrees
with the venue on essentially every settlement and reveals itself on the first comparison. Read
alone it teaches the wrong intuition, because most of the seven defects are the opposite shape.

For a **wrong station** with correlated readings, a **wrong vintage** differing by basis points, an
**interval read as a bound** on mid-ladder strikes, or a **letter convention** that agrees except
on edge prints, `P(our outcome ≠ venue outcome | the bug is present)` is near zero on any given
settlement. Agreement is the default state and mismatch is a tail event. **Six months of green
checks against a bug of that shape carry almost no evidential weight.**

So a check reports not only mismatches but the **size and composition of the sample that could
have produced one** — how many settlements fell in the region where the two interpretations
diverge. A domain whose disagreement region has never been sampled is `INSUFFICIENT`, not `pass`,
however long it has been green.

And one class is invisible to outcome equality entirely: the dropped contract multiplier, where
the event is right, the outcome is right, and only the money is wrong. That is why the statement
reconciliation is a separate form and not an optimisation of this one.

### Coverage is part of the result, or the check rots into a green light

The most likely way this degrades is not a wrong answer — it is a shrinking denominator. Fetches
start failing intermittently, failures become nulls, the comparison runs as an inner join, and the
report says `mismatches: 0` because it never tracked `expected: N, present: N−k`. In an append-only
ledger where quarantine guards reads only, **the absence of a row is not an error and nothing
alerts.** Coverage narrows to a survivorship-biased subset, the column still exists, the report
still renders, and the system has quietly returned to comparing code with code.

Therefore: every run reports expected-versus-present counts; a missing determination for a settled
contract is a **failure of the check**, not an excluded row; and no comparison may be expressed as
an inner join.

The same argument applies one level up, and is not solved here: the watchdog's notion of *which
records should exist* derives from our own contract table, so a contract our model misparsed into
invisibility never raises a missing-record alarm. Recorded as an open limit.

1. **Account reconciliation against the venue's own statement.** Positions, fills, cash and
   realized P&L compared to the venue's record of the same. This is first because it is the
   only form that sees **payoff** rather than **event**: a dropped contract multiplier, a side
   routed backwards, an omitted fee and a mis-booked quantity are all invisible to every
   event-shaped check, while the event, the probability and the settled bit are all perfect.

2. **Agreement with the venue's DETERMINATION.** The previous draft specified this as comparing
   our record against `strike_type` / `floor_strike` / `cap_strike` / `rules_primary` and claimed
   it established "which station, which series, which vintage". Review refuted that: **those
   fields are contract spec, not determination.** None of them is the vintage, none is the
   observation, none is the venue's settled YES/NO. As specified it would have gone green the
   moment the parser copied `strike_type` off the wire while the realize join was still the wrong
   series — a parser-regression test wearing the label of an identity check.

   Spec fields are a **precondition** (did we read the contract correctly). Identity is the
   determination column from the precondition above: the venue's own settled outcome and official
   observation, compared against what we recorded and scored.

3. **Calibration bands.** Predicted probability versus realized frequency, per model, over a
   **deduplicated** population, with the venue's implied probability reported alongside ours.
   MLB's model claims 58.8% and delivers 44.8% over 125 distinct games, against a market off by
   4.3. *Losing to the price you trade against is the signal.* Slow: CPI settles twelve times a
   year and a ladder sharing one print is one observation, not N.

4. **Structural identities the venue's market design guarantees.** Cheapest, and the weakest at
   the thing this ADR is about. A Kalshi scalar ladder is a partition, so settled YES per
   (series, target date) sums to 1 and YES-rate across `≥ x` is monotone in `x`. It catches a
   **shape** error — a ladder settled as nested thresholds — from the first settled ladder.
   It cannot catch a **binding** error: the identity is invariant under any bijection on the
   event space, so a wrong station, a wrong CPI vintage, a uniform off-by-one strike parse and a
   home/away swap all preserve it exactly. And with no external fetch it compares our code to
   our own parser, which is the category of check that missed all seven defects. Treat it as a
   fast parser-consistency test, never as evidence that we settled the venue's event.

### What none of these can do

All four are **retrospective**, so they are blind to the **unexercised branches of the settlement
rule** — fallbacks, voids, ties, halts, source substitutions, revisions after cutoff. A wrong
branch with zero historical firings passes every check until the day it fires, and then it fires
correlated across the whole book.

Concretely: the venue's weather rules name a primary station *and* a designated fallback; the
scorer hard-codes the primary. Eleven months of partition, calibration and sample agreement, all
green. Then an ice storm takes the ASOS offline, the venue settles from the fallback, and every
contract on that date is scored against a different event — the day after every check passed.

The countermeasure is not another statistic, and it is not a committed string either — review
caught that too. Pinning the text of `rules_primary` in CI asserts that a clause *exists*; it
never runs the scorer's fallback path, so the ice-storm case still ships. **The fixture is a
synthetic observation plus the venue's expected action, driven through the scorer**, one per
branch. Rules text is how you *discover* the branches; it is not the test.

### A second class, found by review of this document

**The venue settles on one vintage of an exogenous series; we price from another.** The venue
resolves monthly CPI on the *initial release*; our pricing feed pulls the *revised* release of
the same statistic. Trace it through every form: account reconciliation passes, because we settle
against the venue's actual payouts. Determination agreement passes, because `rules_primary` says
"BLS CPI" and our parser read "BLS CPI" — the strings match. Calibration cannot resolve it,
because CPI settles twelve times a year. The partition holds, because a ladder over the wrong
vintage still sums to 1. And the branch fixture passes, because it pinned the same matching
string.

The parser read the venue's intent correctly. The *data source behind the prediction* pulled a
physically different reality. Nothing venue-derived can see it, because the venue never describes
our feed. Closing this needs an assertion against the **exogenous feed itself** — that the series
and vintage we fetch are the ones the contract names — which is a different anchor from anything
above and is not yet designed.

**A domain with no reality-contact assertion is not considered instrumented**, regardless of its
test count.

### OPEN GAP: the venue supplies the determination and nothing else

*Recorded 2026-09-17 while building the first instrument (`src/sibyl/reality/`, migration 069,
`scripts/check_determination_agreement.py`, weather). It is a limit of what the venue publishes,
not of the implementation, and it is written here rather than worked around.*

§1.0 asks the independent realize leg for **three** things: the settled YES/NO **determination**,
the supporting **official observation**, and the **vintage** of the series resolved against. For
Kalshi weather the venue supplies exactly one of them:

| asked for | what Kalshi serves | consequence |
|---|---|---|
| determination | `result` = `yes` / `no` on a `finalized` market, plus its own `ticker` | captured verbatim; this is the whole instrument |
| official observation | **nothing.** `rules_primary` *names* the source ("The Weather Company") and the station (`CLIMDW`, Chicago Midway) — it does not carry the reading | no observation column exists |
| vintage | **nothing, and nothing to serve** — weather has no release vintage | not applicable to this domain |

**No column named "observation" was created, deliberately.** The available substitute is our own
NWS fetch, and a column holding it would be our number wearing the venue's label — the precise
substitution this ADR's §1.0 was written to forbid. An honest gap beats a dishonest column.

Two consequences follow, and both are live:

1. **Outcome agreement cannot validate CRPS.** CRPS scores a distribution against a realized
   scalar. The determination is a binary verdict, so the check can go green while the scalar the
   weather CRPS scoreboard scored against is a different number read at a different station
   (ours is `KORD`, O'Hare; the venue's is `CLIMDW`, Midway). Outcome agreement is necessary and
   nowhere near sufficient for that scoreboard.
2. **The near-boundary disagreement region is not merely small — it is not computable.** Whether
   a settlement fell close enough to the strike for a wrong station, an interval-read-as-bound or
   an off-by-one parse to flip it is a question about the observed value. `check_determination_
   agreement.py` therefore reports that region as `UNSAMPLED`, never as zero, and the inversion /
   stuck-on-YES / stuck-on-NO regions — which the determination alone *can* size — are reported
   with their counts.

**What would close it:** an assertion against the settlement source itself — The Weather Company's
observation for the station `rules_primary` names, compared against the scalar we scored. That is
a third anchor, distinct from both the venue-determination anchor above and the exogenous-feed
anchor in the CPI-vintage section, it needs a feed we do not hold, and it is not designed.

## Consequences

**Wanted.** A wrong event, a wrong station, a wrong side or a wrong unit becomes a failing check
rather than a silent scoreboard row.

**Both CI and a timer, coupled by a reviewed fixture.** An earlier draft said these run on a timer
"because they must fail when the world moves, not when our code moves." That is a false dichotomy:
**all seven defects entered through code moves.** The architecture is therefore:

- **Pin venue-derived fixtures into CI** — real `strike_type` / `floor_strike` / `cap_strike` /
  `rules_primary` for canonical tickers per domain, captured from the venue and committed. A
  commit that changes our reading of a contract fails against frozen truth, at merge time,
  before anything trades.
- **Run the timer to detect drift *from* that fixture**, which is what catches a venue redesign.
- **A drift alarm means "go review the fixture", never "edit it until green."** Editing a check
  to restore an identity re-freezes today's belief at higher confidence and manufactures a real
  defect out of a false positive. Fixture refreshes get strategy-code-level review.

**Costs.** Form (2) needs venue fetches and a rate-limit budget, and cannot reach markets that
rotated out — for those our own observations are the only archive, and they are the contaminated
ones. Form (3) needs enough settled volume for power and the **deduplicated** denominator: the
MLB ledger holds 554 settled rows over **125 distinct contracts**, one appearing 55 times, so a
row-weighted statistic there is meaningless. Contracts on the same underlying print are one
observation, not N.

**Three states, never two.** Every run reports **pass / fail / insufficient-or-stale evidence**,
with coverage, distinct-contract count and freshness. A check that returns green on an empty
sample, a failed fetch, or an off-season domain is worse than absent, because it converts
"unknown" into "verified" — which is exactly what 34,000 green tests did. A stopped timer emits
nothing and nothing reads as health, so absence-of-run alarms on its own.

**Checks are read-only and must see quarantined rows.** If a check writes `quarantined`, and
every read — *including the check's own next run* — carries `AND NOT COALESCE(quarantined,
FALSE)`, then the check goes green by erasing its own evidence, over a history that is still
poisoned. Reality-contact checks read **with flagged rows visible** and report exclusions;
quarantine remains an operator action taken on what a check reports.

**Therefore quarantine can never be what makes a check pass — and the previous draft said it
was.** Its plan read "passes after the geometry fix lands and the contaminated rows are
quarantined", which contradicts the paragraph above in the same document. Review found that an
operator implementing it literally would write `WHERE NOT COALESCE(quarantined, FALSE)` into the
check in order to satisfy the acceptance criterion, report done, and have built exactly the
erasure this ADR warns against.

The correct sequence, and the only one that ends in a legitimate pass:

1. The check **fails** while flagged rows remain inconsistent with the independent determination.
2. The realize leg is **rebuilt** from the determination column — a separate, explicit operator
   step, because quarantine is a forward read-guard and points already built into a performance
   series survive it.
3. The check passes **on the rebuilt realize**. Quarantined-but-not-rebuilt is `FAIL` or
   `INSUFFICIENT`. It is never `PASS`.

A green check over a history that was flagged but never rebuilt is the same erasure with a log
line attached.

**A failing reality-contact assertion is not automatically a code bug.** It may mean the venue
changed. The response is to go read the venue, not to adjust the threshold until the check
passes — the threshold is the thing under test.

**This invalidates measurement, not just code.** Where an assertion shows we scored the wrong
event, the affected rows are quarantined under the established mechanism (migration 052:
`alpha_event_ledger.quarantined` + `quarantine_reason`, rows flagged and never deleted, every
scoreboard read carrying `AND NOT COALESCE(quarantined, FALSE)`). Quarantine is a forward guard
on reads: points already built into `model_performance_series` survive it, and rebuilding is a
separate explicit operator step.

## Notes on why this was missed for weeks, recorded so the shape is recognisable

- **Urgency is a poor proxy for importance.** Work was selected by what was most visibly broken.
  The audit that found this selected a *dimension* and swept it, which is why it found defects
  in domains nobody had flagged.
- **Summaries were inherited as measurements.** Counts written once were requoted for days
  without re-derivation; several were the scan's denominator rather than its finding (MLB "574
  contaminated rows" → 20; weather "6,428" → 3,063).
- **Review was applied to implementation, not premise.** External review ran on diffs already
  decided upon. The one round that changed an outcome was asked whether the thing was worth
  building.

The operational conclusion is in the decision above: the durable fix is a mechanism that fires
without anyone remembering this, not a document anyone must remember to read.

---

## Erratum 2026-09-30: settled Kalshi markets are archived, not gone

**Status:** Accepted 2026-10-06 (the operator's acceptance is quoted in this erratum's status line, the last line below). The same false fact is corrected in ADR-026 (its Erratum 2026-09-30).

**What was wrong.** Two passages state that settled Kalshi markets cannot be fetched once they leave the public API:

- §Decision, *At settlement time*: "Settled Kalshi markets leave the public API after ~2–3 months. Most of the existing ledger therefore *cannot be re-identified at all* — that history is unrecoverable … A checker that fetches at audit time is not a substitute: it cannot reach the window where the damage already is."
- **Costs:** "Form (2) … cannot reach markets that rotated out — for those our own observations are the only archive".

They leave the LIVE endpoint, `/trade-api/v2/markets`, only. The venue keeps settled markets at `/trade-api/v2/historical/markets` (public: fetched with no credentials; cursor-paginated).

**What was verified** (the requests, times, statuses and body hashes are in `docs/adr/evidence/2026-09-30-kalshi-archive.md`):
- a July 2026 weather market and a December 2025 NFL prop both answer 404 live and are `finalized` with a `result` in the archive;
- the five weather series' whole archive (18,720 KX-era markets, closing 2024-10-25 → 2026-07-30) is every one `finalized` with a `result` and a `settlement_ts`.
- **It does NOT restore** quote or order-book history: the archive holds each market's final state.

**What this changes.**
- The quoted sentences are superseded as statements of fact. For the settled markets sampled, the venue's determination can be re-fetched, so that history is not unrecoverable, and an audit-time fetch CAN reach a finalized market's determination through the archive.
- **Not changed:** the decision to capture at settlement time and append-only, and the rule that a later check replays the record. A capture still records what we saw when we acted.
- **Decided elsewhere:** one use of the archive, the fallback for R3's positions-on-finalized leg (ADR-026 Erratum 2026-09-30, tau's ruling of 2026-09-30).
- **Opened, not decided here, for the operator:** the broader policy, meaning whether other audit-time checks read the archive, and whether old determinations are backfilled from it. Until it is decided, nothing is backfilled.
  - **Decided 2026-10-06 by the operator** (quoted below):
    - the correction;
    - low-volume lookups of the archive from gmk when a live market page has vanished (answers 404).
    - The question noted that this lets the quarantined July rows be recovered.
  - **Not part of that answer; tau's PM ruling, 2026-10-06:** the lookups are paced, and that recovery (#2420) waits until after look-1.
  - **Still open:** a bulk backfill of history older than ADR-026's windows.

**Erratum status:** Accepted 2026-10-06 (proposed 2026-09-30). The operator (dro) answered "Yes, accept both" when tau asked "Accept the Sept 30 correction (Kalshi archives settled markets) and allow low-volume lookups of Kalshi's archive from gmk when a live market page has vanished? This also lets us recover about 1,000 quarantined July rows."
