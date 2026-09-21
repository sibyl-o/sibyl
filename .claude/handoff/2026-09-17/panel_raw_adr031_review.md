## External Code Reviews  —  **Focus:** Try to REFUTE this document, not confirm it. Four things specifically. (a) What in it is false, overstated, or internally contradictory — quote the sentence. (b) Name a concrete defect of exactly the class this ADR exists to catch (we compute a different thing than the venue settles) that would pass every one of the four forms AND the branch-fixture countermeasure. (c) An operator implements this plan literally and reports "done". What did they most likely build that looks correct and is not? Be specific about the artifact. (d) Where does the prescription contradict the system it is prescribed for, given the stated architecture (append-only ledger, quarantine as a forward read-guard, solo operator, 2-3 month venue API retention)? Do not assume the ADR's own reasoning is sound because it cites a prior review.

---

### Gemini

Here is the review of ADR-031, focused on refuting the document according to your constraints. 

### 1. Internally Contradictory Acceptance Criteria (Addresses Prompts A & C)
**Severity: CRITICAL**

**Problem (A):** The document contains a direct contradiction between its core architectural rules and its executable plan. 
*   **Quote:** In Consequences: *"Reality-contact checks read **with flagged rows visible** and report exclusions; quarantine remains an operator action taken on what a check reports."*
*   **Quote:** In Plan 1.1 Acceptance: *"[The check] passes after the geometry fix lands and the contaminated rows are quarantined."*
*   **Why it matters:** If a check sees flagged rows (as mandated), then merely setting `quarantined=TRUE` on those rows cannot make the check pass. The append-only poisoned rows are still in the read path.

**The Resulting Artifact (C):** An operator implementing this plan will build `scripts/check_ladder_partition.py`, and to fulfill the acceptance criteria ("passes after... rows are quarantined"), they will write a SQL query containing `WHERE NOT COALESCE(quarantined, FALSE)`. They will report "done" because the script perfectly satisfies Plan 1.1. 
*   **The flaw:** They have literally built the exact anti-pattern the ADR warns against: a check that *"goes green by erasing its own evidence."* The check will silently ignore historical structural breaks, defeating its entire purpose.

**Suggested Fix:** Change Plan 1.1's acceptance criteria to: "passes after the geometry fix lands **and the ledger is explicitly rebuilt to correct the historical rows**." Quarantining must only silence downstream alerts, not the reality-contact check itself.

### 2. Blind Spot: The Exogenous Data Binding Defect (Addresses Prompt B)
**Severity: HIGH**

**Problem:** The ADR claims that the four forms + fixtures will catch defects where we compute a different thing than the venue settles. This is false for **semantic data-source mismatches in the predict leg**. 

**Concrete Defect:** The venue settles on the **initial release** of a government economic statistic (e.g., Non-Farm Payrolls or CPI). Our pricing model fetches the **revised** release of that exact same statistic. 
*   **Passes Form 1 (Recon):** We settle our accounts using the venue's actual payouts, so P&L and cash perfectly reconcile. 
*   **Passes Form 2 (Sampled Agreement):** The venue API's `rules_primary` says "BLS CPI". Our parser reads "BLS CPI". They match.
*   **Passes Form 3 (Calibration):** As the ADR itself states, CPI settles 12 times a year, so a statistical calibration band lacks the sample size to fail within any reasonable timeframe.
*   **Passes Form 4 (Structural Identity):** Our model's internal probability ladder for the revised CPI correctly sums to 1. 
*   **Passes Countermeasure (Fixtures):** The fixture successfully pins the string "BLS CPI".

**Why it matters:** The system relies on this ADR as a complete net for event-mismatch ("we compute a different thing"). It fails to recognize that if the parser correctly reads the venue's intent, but the *pricing data source* pulls a physically different reality, all venue-derived checks will pass. 

**Suggested Fix:** Acknowledge this class of defect. Form 2 (or a new Form 5) must assert against the *exogenous data feed itself*, not just the venue's structural definition of it. 

### 3. Architectural Contradiction: Venue Retention vs. Drift Timer (Addresses Prompt D)
**Severity: HIGH**

**Problem:** The plan prescribes a continuous timer to detect API redesigns, which is structurally incompatible with the venue's API retention policy and solo-operator capacity.

**The Contradiction:** 
*   The ADR mandates: *"Pin venue-derived fixtures into CI... for canonical tickers"* and *"Run the timer to detect drift from that fixture, which is what catches a venue redesign."* 
*   The Architecture context states: *"Settled Kalshi markets leave the public API after ~2-3 months."* 
*   **Why it matters:** A timer cannot detect "drift" in a canonical fixture if the venue deletes the canonical ticker after 90 days. The timer's fetch will return an HTTP 404 (or API equivalent). Per the ADR, *"a fetch failure is UNKNOWN, never PASS"*, meaning the timer will constantly drop out of green. 
*   A solo operator will be forced to manually rotate the "canonical" fixtures every 2 months just to keep the timer alive, which creates toil and risks introducing manual errors during rotation.

**Suggested Fix:** Do not use historical canonical tickers for the continuous drift timer. The timer must dynamically sample *currently active* contracts that map to the pinned branches of `rules_primary`, comparing the active contract's schema against the pinned schema, rather than polling for a specific, expiring ticker ID.

### 4. Architectural Contradiction: State Mutation vs Append-Only (Addresses Prompt D)
**Severity: MEDIUM**

**Problem:** Plan 1.1 assumes a state change ("passes after... rows are quarantined") that contradicts the system's forward-read guard architecture.

**The Contradiction:**
*   The Architecture context states: *"quarantine is a forward guard on reads only, so points already built into a performance series survive it and rebuilding is a separate explicit step."*
*   If Form 4 (structural identities) and Form 3 (calibration) evaluate performance series or aggregated data (which they must, to span 125 distinct contracts), quarantining the underlying ledger row does *nothing* to the aggregated series. The poisoned data survives. 
*   **Why it matters:** The prescription ("quarantine the rows to pass the check") is physically impossible in this architecture without adding a ledger rebuild step. 

**Suggested Fix:** Explicitly state in the Consequences that responding to a failed reality-contact check requires an operator to quarantine the bad rows **and** execute the explicit series-rebuild process before the check can evaluate the new state.

---

### OpenAI

**Request changes.** Independent evidence, explicit UNKNOWN states, and preserving quarantined evidence are good requirements. But the executable plan can produce green checks while the system still trades the wrong event or publishes contaminated performance.

1. **HIGH — The checks never require the forecast’s event to equal the executed contract’s event.**

   > “it is the only event-shaped form that can establish **identity**: which station, which series, which vintage.”

   Agreement establishes identity for the records compared. It does not establish that those records describe the event whose probability drove the order.

   **Concrete counterexample:** the model correctly forecasts Tuesday’s temperature event A at 0.80 and Wednesday’s event B at 0.20. A queued signal references a mutable `current_contract`; a refresh changes it to B before execution. The system buys B at $0.31 using A’s probability. It computed Tuesday’s event, but the purchased contract settles Wednesday’s.

   Every prescribed check can pass:

   | Check | Why it passes |
   |---|---|
   | Account reconciliation | The B purchase, quantity, cash movement, and settlement are booked correctly. Reconciliation permits correctly recorded losses. |
   | Venue agreement | B’s recorded bounds, station, date, and outcome correctly describe B. Even exhaustive sampling passes. |
   | Calibration | Stored forecasts remain correctly keyed: A’s probability is evaluated against A, B’s against B. Both models can be perfectly calibrated. Nothing requires evaluating the probability actually consumed by the B order. |
   | Structural identities | Both dates have complete, valid ladders and correct settlements. |
   | Branch fixtures | Every settlement branch resolves correctly for both contracts. The defect is in connecting a correct forecast to an order. |

   Independent prediction and realization anchors do not prevent a wrong connection between otherwise correct components.

   **Fix:** require an immutable event identity connecting model inputs, forecast, decision, quote, submitted order, and settlement. Persist the actual probability consumed alongside the forecast ID and executed contract. Assert agreement before submission, and test interleaved signals for two valid contracts with different dates and opposing probabilities.

2. **HIGH — The quarantine acceptance criterion contradicts the required audit scope.**

   > “Reality-contact checks read **with flagged rows visible** and report exclusions”

   > “passes after the geometry fix lands and the contaminated rows are quarantined.”

   Quarantine does not correct an append-only historical record. Fixing the parser changes future computation; flagging old rows changes their eligibility for downstream reads. Neither makes the historical assertion true.

   **The most likely superficially correct artifact** is `check_ladder_partition.py` querying the normal scoreboard view, inheriting `AND NOT COALESCE(quarantined,FALSE)`. Its timer turns green after quarantine, satisfying §1.1 by implementing the exact evidence-erasure behavior the consequences prohibit.

   A second misleading artifact is the existing performance series: it still contains points built from those rows, even though the source query now excludes them.

   **Fix:** distinguish historical violations, containment status, and current-contract validity. Historical findings remain visible after quarantine; containment can separately pass. If “recovered” includes trustworthy performance, require explicit invalidation/rebuilding and verification of affected derived series. Otherwise state that performance integrity remains unresolved.

3. **HIGH — The plan consumes expiring evidence without specifying how to preserve it.**

   > “Sample settled contracts, fetch the venue’s record”

   > “Run the timer to detect drift *from* that fixture”

   Under the supplied retention limit, historical contracts become unverifiable after roughly 2–3 months. Canonical fixtures preserve a few examples, not the contracts behind the ledger. A timer fetching the original canonical ticker eventually tests availability; one fetching newer contracts needs an explicit rule for selecting comparable contracts and distinguishing normal strike/date changes from rule changes.

   This also creates survivorship bias: recent fetchable contracts can look healthy while older contaminated exposure is no longer inspectable.

   **Fix:** archive venue terms and relevant metadata at admission/trade time, then archive settlement evidence before expiry. Preserve contract identifiers, capture timestamps, rule versions, and provenance. Make missing historical evidence an explicit coverage gap. Define drift against newly offered contracts in each supported rule family, rather than repeatedly fetching a frozen ticker.

4. **HIGH — “Venue-derived fixture” does not specify an independent expected answer.**

   > “A commit that changes our reading of a contract fails against frozen truth, at merge time, before anything trades.”

   A frozen API response freezes input. It does not, by itself, specify the correct interpretation or prove that production uses it. Expected values generated by the current parser simply freeze the current misunderstanding. Likewise, one fixture per named branch can exercise the branch body without testing the condition that should select it.

   A plausible completed artifact is a directory of authentic venue JSON plus parser snapshots, all green, while the production pricing path still takes its station or series from a separate ticker heuristic.

   **Fix:** require independently reviewed expected event definitions and settlement results, with the supporting rule passage identified. Fixtures must test branch selection conditions and boundaries, and exercise the production path that supplies the forecast and order. Define this acceptance contract explicitly; authentic input alone is insufficient.

5. **MEDIUM — The structural-form claims overstate both its guarantees and its limitations.**

   > “A Kalshi scalar ladder is a partition”

   A scalar ladder is a partition only when the selected contracts are mutually exclusive and exhaustive over the applicable settlement states. Deduplicating purchased contracts does not establish completeness.

   > “It catches a **shape** error from the first settled ladder.”

   A single realized value need not fall in the region where incorrect geometries differ. Conversely, an incomplete selection of correctly interpreted contracts can fail a sum-to-one test. If settled bits come directly from the venue, they can satisfy the partition while the pricing parser remains wrong.

   > “the identity is invariant under any bijection on the event space.”

   Partition cardinality survives relabeling, but monotonicity relative to fixed numeric strike labels does not survive arbitrary permutations. This sentence conflates different invariants.

   **Fix:** state each property’s prerequisites and inputs separately. Test geometry over boundary values independently of observed settlements. Replace “If it passes on today’s data, it is not implemented correctly” with a pinned counterexample whose violation of the particular invariant has been independently demonstrated.

6. **MEDIUM — “All four are retrospective” is false and unnecessarily postpones detection.**

   > “All four are **retrospective**, so they are blind to the **unexercised branches of the settlement rule**”

   Outcome and account comparisons are retrospective. Station, bounds, source, and rule-version agreement can be checked before trading. The ADR’s own CI-fixture prescription is prospective.

   Also, a branch that has never fired historically is not necessarily undetectable: comparing the implemented rule with published terms can reveal an omitted fallback immediately. The actual limitation is insufficient evidence about semantics and execution, not retrospectivity across all four forms.

   **Fix:** separate pre-trade contract interpretation checks from post-settlement outcome checks. Require review or rejection of unsupported rule variants before exposure. Retain branch fixtures, but describe their limits without treating historical firing as the only possible source of evidence.

7. **HIGH — The operational acceptance criteria do not implement the promised health semantics.**

   > “Three states, never two.”

   > “A stopped timer emits nothing and nothing reads as health, so absence-of-run alarms on its own.”

   Yet the executable plan specifies an `OnFailure=` pager and a doctor column. Neither establishes an independent absence-of-run detector. A stopped timer never starts a failing service. An UNKNOWN result that exits successfully will not trigger `OnFailure=`; treating every UNKNOWN as failure can instead produce persistent off-season or expired-evidence pages for the solo operator.

   Printing coverage and freshness also does not define what evidence is sufficient for PASS.

   **Fix:** add acceptance criteria for per-domain evidence thresholds, freshness deadlines, expected schedules, and independently checked run receipts. Test stopped timers, failed fetches, empty populations, and partial coverage. Define how UNKNOWN affects health and paging, and make doctor report evidence state rather than merely the presence of a check.

8. **MEDIUM — The calibration acceptance risks preserving the aggregation mistake as its oracle.**

   > “A correct implementation flags MLB today.”

   > “over a **deduplicated** population”

   Deduplicated by what: contract, game, settlement print, forecast timestamp, or trade decision? Multiple contracts can share one outcome; multiple predictions for one contract need a selection policy. Distinct-contract count does not establish independent observations.

   Moreover, calibration or underperformance against market prices does not identify a wrong event. Correctly bound forecasts can fail; incorrectly bound forecasts can pass through pooling or coincidence.

   **Fix:** specify the estimand, observation unit, forecast-selection policy, dependence handling, and benchmark timestamp. Pin the historical cohort and independently calculated expected result for regression testing. Live acceptance should validate the procedure and evidence sufficiency, rather than require a particular contemporary alarm.

The central missing requirement is **proof that the probability used for each order describes the contract that order actually buys**. The four forms provide useful evidence, but neither their combination nor settlement-branch coverage establishes that connection.

---

### Grok

**This ADR does not close the class it was written for.** It ranks checks, then specifies them so the ranking cannot do the work. Several acceptance lines train an implementer to reproduce the failure mode the decision text just warned about.

---

### CRITICAL — Plan 1.1 and the quarantine rule cannot both be true

**Problem.** Decision: a form is void unless predict and realize are independently anchored; checks **must see quarantined rows** or they go green by erasing evidence. Plan 1.1: *“fails on today's weather history; passes after the geometry fix lands and the contaminated rows are quarantined. If it passes on today's data, it is not implemented correctly.”*

**Why it matters.** Append-only ledger; quarantine is a **forward read-guard**; `AND NOT COALESCE(quarantined,FALSE)` is already on every scoreboard read; rebuild is a separate step the plan never requires. After a geometry fix, old rows still have the old outcomes. The only way 1.1 goes green “after quarantine” is to apply the same filter the ADR forbids — or to treat “report exclusions” as a pass, which is the same erasure with a log line.

**Fix.** Delete “passes after … quarantined” as acceptance. Require: (i) check **always** reads flagged rows and **fails while they remain inconsistent with independently fetched venue results**; (ii) an **explicit rebuild** of the realize leg from a non-parser source; (iii) pass only on the rebuilt realize, with quarantined-but-not-rebuilt as `FAIL` or `INSUFFICIENT`, never `PASS`.

---

### CRITICAL — Form 2 claims “identity” and then does not compare the settled event

**Problem.** Quoted: *“it is the only event-shaped form that can establish **identity**: which station, which series, which vintage.”* Compare the actual comparison: *“compare our recorded outcome, strike geometry, settlement source and station against the venue's `strike_type` / `floor_strike` / `cap_strike` / `rules_primary`.”* 1.3 acceptance: *“must report station CLIMDW and geometry `between`, disagreeing with what the parser records.”*

Those venue fields are **contract spec**, not determination. None of them is vintage. None is the observation. None is the venue’s settled YES/NO. The one numbered acceptance is a parser-regression on two metadata strings for one ticker.

**Why it matters.** This is the form that was supposed to catch “we compute a different thing than the venue settles.” As written it can go green the moment the parser copies `strike_type` off the wire, while the realize join is still the wrong series.

**Fix.** Form 2’s realize leg is the venue’s **settlement result / determination / official observation**, fetched by a path that does not share code with the pricing parser. Spec fields are a precondition, not identity. 1.3 acceptance must require disagreement on **settled outcome or observation**, not only `CLIMDW`/`between`.

---

### HIGH — The anchoring precondition is declared, then every form below is specified without it

**Problem.** *“Every form below is void without this.”* The plan never splits the parser that priced the contract from the realize leg. 1.0 is a replay of known options rows. 1.1 is a ledger partition. 1.2 is a known MLB snapshot. 1.3 is spec fields. 1.4 is `rules_primary` text.

**Why it matters.** By the ADR’s own rule, an operator can ship 1.0–1.5 and still have **void** forms. That is the 34,000-test situation again: gates that compare us to us.

**Fix.** Make a second writer mandatory: venue settlement (or a second-source observation) lands in the ledger through a different module than the ticker parser. Every form’s realize side is defined as that column. No script in the plan is “done” until it reads it.

---

### HIGH — Structural identity is correctly demoted, then used to sign off the weather bug

**Problem.** *“the partition identity is satisfied by construction”* and *“invariant under any bijection on the event space”* and *“never as evidence that we settled the venue's event.”* Then 1.1 is the weather acceptance gate, with a pager, and *“if it passes on today's data, it is not implemented correctly.”*

Those cannot be held together. If partition is tautological under a bijection, it is the wrong sign-off for a **binding** defect. If today’s one-sided parser **breaks** the partition, 1.1 can fail for **shape** while **wrong station / wrong product / wrong day** still partitions and ships. The sentence *“satisfied by construction”* is also false of the actual weather parser — which is the only reason 1.1 can fail today — so the decision overstates the tautology and the plan over-trusts the check.

**Fix.** Keep form 4 as a cheap parser-consistency timer with **no** domain-fix acceptance. Weather sign-off is form 2 against **determinations**, plus recon on held weather, plus a rebuilt realize.

---

### HIGH — Incomplete ladders on this ledger make 1.1’s “must fail today” the wrong test

**Problem.** The book is not the venue’s full partition. You have 554 settled rows / 125 contracts, not every rung. *“settled YES per (series, target date) sums to 1”* is false as a ledger query whenever you did not trade the whole ladder, voids exist, or a top/bottom rung is missing.

**Why it matters.** A literal 1.1 will fail today for **missing rungs**, which the operator will “fix” by restricting to complete ladders or excluding quarantined rows — and can then pass **without** a geometry fix, violating *“if it passes on today's data, it is not implemented correctly”* in the other direction.

**Fix.** Partition only over a **venue-complete** rung set keyed by series+expiry from the venue, not from our fills. Missing rungs → `INSUFFICIENT`, not fail/pass.

---

### HIGH — 2–3 month API retention vs “the only identity form” and the drift timer

**Problem.** Settled markets leave the public API in ~2–3 months. Form 2 still has to establish identity. Consequences: timer detects drift **from** the CI fixture; fetch failure is UNKNOWN.

**Why it matters.** Most of the ledger, including the contract that appeared 55 times, **cannot** be re-identified. After rotation the timer is permanently UNKNOWN or it starts treating a cassette as the venue. “Drift from fixture” cannot be distinguished from “market gone.” Solo operator, 500 units: UNKNOWN becomes silence.

**Fix.** At settlement time, persist the venue determination (and spec) in the **append-only** ledger via the independent writer, while the API still has it. Later checks replay **that** record. Timer drift is against a new **live** sample of still-listed markets, with UNKNOWN paging on coverage/freshness, not against expired tickers.

---

### MEDIUM — Recon is ranked first for an event-identity ADR, and 1.0 does not specify whose P&L

**Problem.** *“This is first because it is the only form that sees **payoff** rather than **event**: … while the event, the probability and the settled bit are all perfect.”* 1.0 acceptance is only the multiplier replay before/after #2210.

**Why it matters.** Payoff matching is a **different class**. Wrong event with the same bin, unheld contracts, and “our P&L” taken from the venue statement all leave recon green. Ranking it first, then accepting a local goldens replay, does not instrument event identity.

**Fix.** Recon remains mandatory for multiplier/side/fee/qty. It is not evidence of event identity. Require venue statement cash/positions/fills **and** a separate internal P&L computed from the **independent** realize column; disagreement is in-scope. 1.0 must not be only #2210.

---

### MEDIUM — Calibration is skill, not identity; the MLB line is a golden

**Problem.** *“Losing to the price you trade against is the signal.”* 1.2: *“A correct implementation flags MLB today.”*

**Why it matters.** 58.8 vs 44.8 on the **right** event is a bad model. On the **wrong** event it is indistinguishable from that if realize is ours. The plan makes “flags MLB today” the definition of done — a snapshot, not a band, and not independent anchoring.

**Fix.** Calibration only after realize is venue-anchored. “Flags MLB” is a smoke test, not acceptance that the form exists. Dedup by contract is right for frequency and **wrong** as a substitute for form 1 (55 prints of one contract are P&L concentration).

---

### MEDIUM — Branch fixtures as specified do not exercise unexercised branches

**Problem.** *“The countermeasure is not another statistic. It is reading `rules_primary` for the branches and pinning a fixture per branch, including the ones that have never fired.”* 1.4 is that sentence as a bullet.

**Why it matters.** The hole is **scorer control flow** (fallback, void, tie, halt, substitution). A committed `rules_primary` string does not run those paths. The ice-storm example still ships if CI asserts the clause exists in the blob.

**Fix.** Per branch: synthetic observation + expected venue action (fallback station id, void, delay) **through the scorer**, in CI. Rules text is how you discover branches, not the fixture.

---

### MEDIUM — Operationalization is inverted from the stated ranking

**Problem.** Identification order: recon → sample identity → calibration → partition. Plan: pager on **partition** (“not a CI check”); recon is a replay script; identity sample is one ticker’s metadata.

**Fix.** CI + timer on recon and on determination agreement. Partition is cheap and silent-unless-shape-breaks. Doctor “INSTRUMENTED” means independent realize coverage and freshness, not script presence (1.5 as written will be a file-existence column).

---

## (a) False, overstated, or internally contradictory

Quote 1: *“If the ledger's outcome is computed by the same parser that priced the contract, calibration measures us against us and the partition identity is satisfied by construction. Every form below is void without this.”*

False on partition (today’s weather parser is not a partition, which is why 1.1 can fail). Contradicted by the plan, which never supplies a non-parser realize leg and still treats 1.1–1.4 as gates. If the precondition were enforced, the plan as written is all void.

Quote 2: *“it is the only event-shaped form that can establish **identity**: which station, which series, which vintage.”*

Overstated / false given the field list. `strike_type` / `floor_strike` / `cap_strike` / `rules_primary` do not carry vintage or the settled observation. 1.3’s acceptance does not even use outcome.

Quote 3: *“passes after the geometry fix lands and the contaminated rows are quarantined”* vs *“Checks are read-only and must see quarantined rows.”*

Direct contradiction. In this architecture the second sentence is the one that matches reality; the first is how the check goes green by erasure.

Quote 4: *“This is first because it is the only form that sees **payoff** rather than **event**”* in a document whose motivating class is **event** mismatch.

Category error, not an ordering. Payoff-equivalent wrong events are in the motivating sweep (wide weather bins; CPI prints that coincide).

Quote 5: *“Losing to the price you trade against is the signal.”*

Overstated. That is negative edge or miscalibration on whatever realize you fed it. It does not identify a different event.

---

## (b) A defect in the target class that passes all four forms **and** the branch-fixture countermeasure

**Wrong observation product at the same named station, with bin width coarser than the disagreement.**

Concretely: KXHIGHCHI (and the rest of the high-temp ladder) is still realized from a **METAR-derived daily max** joined on ICAO KMDW, while the venue settles the **NWS Daily Climate Report TMAX** at CLIMDW / WBAN 14819. Parser now writes `strike_type=between`, the same floor/cap, station CLIMDW, and the full `rules_primary` (primary CLIMDW, ASOS fallback, void-if-both-missing). Bins are several °F wide. METAR-max vs CLI TMAX disagree by 1°F on some days and **do not cross a strike** on any day you held, nor on any day still in the 2–3 month API window.

| Gate | Why it stays green |
|---|---|
| **1 Recon** | Fills/cash/venue P&L are the venue’s event. Held positions did not sit on a crossed strike. Internal research outcomes never enter the statement. |
| **2 Sample agreement** | Spec matches: `between`, floor, cap, CLIMDW, `rules_primary`. 1.3 acceptance is exactly those strings. Determination is not compared. |
| **3 Calibration** | Realize is still our METAR series (us vs us), or the bin flips are too rare to leave the band. MLB 58.8/44.8 still “flags today.” |
| **4 Partition / monotone** | One bin YES under either product. Binding error; identity is invariant under that bijection — the case form 4 admits it cannot catch. |
| **Branch fixtures** | `rules_primary` branches are station fallback and void, not “METAR vs CLI” or inclusive endpoints. Fixtures for never-fired fallback/void do not execute the climate-product join. |

Same class as the sweep: **we compute a different series than the venue settles**, with a parser that “consults” `strike_type`/`rules_primary` and still binds the wrong print. Sibling that also survives: **`[floor,cap]` vs `(floor,cap]` / round-then-compare** when no in-sample print lands on a strike.

---

## (c) Literal “done”: what they actually built

Not a venue-anchored realize path. A **golden suite of the acceptance sentences**, which this codebase already knows how to manufacture (CI ratchets, code vs code).

Most likely single artifact: **`scripts/check_venue_agreement.py` + a committed KXHIGHCHI cassette** (or live fetch used only to read spec fields) asserting `station == CLIMDW` and `geometry == between`, mapping fetch errors to UNKNOWN, plus **`scripts/check_ladder_partition.py` as an OnFailure timer running the house scoreboard SQL including `AND NOT COALESCE(quarantined,FALSE)`** so 1.1 “passes after quarantine.”

Alongside that: `check_venue_reconciliation.py` replaying the #2210 options rows only; `check_calibration_band.py` hard-failing the stored 58.8/44.8 MLB snapshot; JSON snapshots of `rules_primary` for a handful of canonical tickers; `sibyl doctor` a boolean “script exists per domain.”

That set is **green, scheduled, loud on the known bugs, and still the parser talking to a file it wrote.** The cassette becomes the venue when the market ages out. Doctor shows INSTRUMENTED.

---

## (d) Prescription vs this system (do not take the ADR’s word)

1. **Quarantine grain.** System invariant: every read drops quarantined rows; quarantine does not rebuild series. Prescription: checks must see those rows **and** 1.1 must pass once they are flagged. An operator copying any existing query will implement the forbidden filter and call it done. The ADR fights 34,000 tests of house style.

2. **Append-only + no rebuild in the plan.** Geometry fix cannot change history. Points already in a performance series **survive** quarantine. Calibration and partition on “today’s weather history” are then either permanently dirty or green via exclusion. The architecture already said rebuild is a separate step; the plan pretends quarantine is the realize fix.

3. **Retention.** Identity-by-live-fetch is incompatible with 2–3 month drop-off and with 554 historical rows. Pinning canonical tickers in CI does not re-identify expired markets. The letter-on-the-ticker defect (same letter, both directions, same day) is exactly what a **canonical** fixture misses.

4. **Solo operator, ~500 units.** OnFailure pager on the **weakest** check, three-state UNKNOWN, “go review the fixture, never edit until green”: after rotation, review has no API object. UNKNOWN or a stopped timer among 500 units will be read as health, which the ADR already says is worse than absent — and then specifies a design that produces that state in a quarter.

5. **One parser still owns both legs.** The system that missed all seven never consulted `strike_type`/`floor`/`cap`/`rules_primary`. This plan **pins those fields** for canonical tickers; it does not force a different realize writer. Copying venue spec into the DB at ingest makes form 2 tautological (us vs our snapshot) while the observation join stays the old ETL.

6. **Doctor 1.5 vs “not considered instrumented.”** In a repo that already equates test count with instrumentation, a per-domain column keyed off script presence will label weather INSTRUMENTED as soon as the five files exist — the opposite of the decision sentence.

The revision is right to demote partition. It then **operationalizes partition, goldens, and spec-field agreement**, which is the previous mistake with new names.

---

### DeepSeek

[ERROR] DeepSeek (deepseek-v4-pro) HTTP 402: Insufficient Balance

---

### GLM

# Review: docs/adr/031-assert-against-reality.md

The document's core move — ranking the four forms by what they *identify* rather than what they cost, and demoting structural identities — is correct and the fallback-station analysis is genuinely good. But the revision overcorrected, and the PLAN section contradicts the CONSEQUENCES section in at least one place that makes an acceptance criterion unsatisfiable as written. Findings below, ordered by severity.

---

## (a) What is false, overstated, or internally contradictory

**CRITICAL — The anchoring precondition is load-bearing and has no acceptance criterion.**
> "If the ledger's outcome is computed by the same parser that priced the contract, calibration measures us against us... Every form below is void without this."

The PLAN never specifies, for any of the five items, *where the realize leg's outcome comes from*. 1.2 says "A correct implementation flags MLB today" — against which outcome column? If `check_calibration_band.py` reads the ledger's `outcome` field, and that field is written by the same settlement pipeline under test, the precondition is violated and the check is void by the document's own rule. Same for 1.3: our "recorded outcome" is written by the code under test. The single most important requirement in the ADR is stated once, in italics-adjacent prose, and then never operationalized. **Fix:** add an acceptance criterion per form naming the independent data path (e.g., "1.2's realize leg reads venue settlement payouts via the account-statement path, not the scorer's outcome column") and a test that fails if the two legs share a module.

**CRITICAL — Acceptance 1.1 is unsatisfiable under the CONSEQUENCES section.**
> "Checks are read-only and must see quarantined rows... Reality-contact checks read **with flagged rows visible**"

versus

> "Acceptance: fails on today's weather history; passes after the geometry fix lands and the contaminated rows are quarantined."

These cannot both hold. Quarantine is a forward read-guard on scoreboard reads; it does not delete rows, and the check is required to see flagged rows. Therefore the contaminated rows remain in the check's population and the partition still fails after quarantine. The only ways to make 1.1 pass are (i) filter `AND NOT quarantined` inside the check — which is precisely the "goes green by erasing its own evidence" pattern the CONSEQUENCES section forbids — or (ii) rebuild the contaminated rows, which the stated architecture says is "a separate explicit step" that this plan never schedules. **Fix:** either schedule the rebuild as part of 1.1's acceptance, or restate the pass condition as "fails on flagged rows and reports them as N excluded."

**HIGH — "Instrumented" is satisfied by the weakest form.**
> "A domain with no reality-contact assertion is not considered instrumented, regardless of its test count."

Form 4 is an admissible reality-contact assertion, and the document itself says it "compares our code to our own parser, which is the category of check that missed all seven defects." So a domain instrumented *only* with a partition check reads INSTRUMENTED in `sibyl doctor` while being exactly as blind as before the ADR. The definition contradicts the analysis. **Fix:** the doctor column should report the *strongest* form present per domain (e.g., `INSTRUMENTED(payoff)` / `INSTRUMENTED(event)` / `PARSER-ONLY`), not a boolean.

**HIGH — Branch fixtures for never-fired branches violate the ADR's own anchoring precondition.**
> "pin a fixture per branch, including the ones that have never fired."

A fixture for a branch with zero historical firings cannot be captured from a venue settlement — there is none. It can only be hand-constructed from the operator's reading of `rules_primary` prose. That is our-code-tested-against-our-reading, the exact category the ADR spent its first page disqualifying. The letter-maps-to-both-directions defect *was* a misreading of venue prose. **Fix:** acknowledge this explicitly and require that never-fired-branch fixtures be reviewed against the venue's prose by a different mechanism than the one that wrote the scorer (e.g., transcribe the rule's comparator/rounding/source-product into an executable assertion *before* reading the scorer's code, so the fixture isn't reverse-engineered from the implementation).

**MEDIUM — "It catches a shape error from the first settled ladder" is overstated.**
The partition identity requires the *complete* ladder per (series, target date). A solo operator's ledger holds rungs that were traded; a partial ladder trivially sums to ≤1 and the identity is vacuous. Nothing in the plan verifies ladder completeness, and the dedup instruction ("Deduplicate by contract first") operates on contracts, not ladders. **Fix:** require the check to report ladder completeness and mark incomplete ladders UNKNOWN.

**MEDIUM — The 554/125 dedup is suppressing an alarm.**
One contract appearing 55 times means the ingestion pipeline wrote settlement rows 55 times for one contract. Instructing the check to dedup as step one hides an ingestion defect behind the reality-contact check. The duplication ratio should itself be a reported anomaly. **Fix:** dedup, but fail/report on duplicate settlement writes.

**LOW — The DECISION and CONSEQUENCES sections state different architectures.**
> "first-class gates, run on a schedule against live data"

The CONSEQUENCES section explicitly revises this to CI-plus-timer coupled by fixture. Leave the revision note in the decision text or readers will implement the schedule-only version.

**LOW — "Losing to the price you trade against is the signal" is overstated.**
Losing to the market is neither necessary nor sufficient for an event-identity error; it conflates edge quality with correctness. Also, form 3 requires the venue's implied probability *recorded at decision time* — post-settlement it is unrecoverable. The plan never prescribes capturing it. **Fix:** require the trade-time venue midpoint in the ledger as a prerequisite for 1.2.

---

## (b) A defect of exactly the target class that passes everything

**Within-branch operand substitution: the scorer fetches the wrong data product but labels it correctly.**

The venue's weather rules settle on, say, the NWS CLI daily summary for a named station; our scorer instead reads the real-time ASOS METAR daily max, and records `source=CLI, station=<correct>` because the label is hardcoded. The two products agree on ~97–99% of days; they diverge on correction/revision days, and the divergence only changes an outcome when it crosses a strike.

- **Form 1:** passes whenever positions are exited before settlement (fills and cash match the venue regardless), and a rare held mismatch is small enough to attribute to fees.
- **Form 2:** as specified, compares "our recorded outcome, strike geometry, settlement source and station" — the source/station comparison is string-equality against a *self-reported* label written by the code under test. It matches. The outcome agrees on all non-correction days; with rate-limited sampling over a small book, it passes for months. Note the check as specified never compares the underlying observation value or fetch provenance.
- **Form 3:** the flip rate is ~1%, inside any calibration band.
- **Form 4:** on a divergence day the YES rung flips from [70,72) to [72,74); the sum is still 1 and monotonicity holds — the ADR's own "invariant under any bijection" concession covers this exactly.
- **Branch fixtures (1.4):** the fired branch is "primary station, primary product, no fallback" — correctly identified, correctly pinned. 1.4 pins fixtures *per branch*: it enumerates rule topology, not operands. A fixture asserting `parse(ticker).floor_strike == 50` does not assert which URL the scorer fetches.

The general refutation: the four forms plus branch fixtures cover **topology** (which branch, which station, which geometry) and **aggregate payoff**, but not **operand provenance and precision inside the fired branch** — rounding, comparator strictness, product vintage, unit conversion. Form 2 is the only form positioned to catch it, and as specified it compares self-reported labels within a 2–3 month window.

**Fix:** form 2 must compare provenance, not labels: the actual fetched URL/product identifier recorded at fetch time by the fetch layer (not the scorer), plus the raw observed value alongside the outcome, so a divergence day is visible even when the YES/NO bit happens to agree.

---

## (c) What the operator most likely builds that looks correct and is not

The artifact: a `fixtures/venue/` tree of YAML files containing verbatim `strike_type`/`floor_strike`/`cap_strike`/`rules_primary` per canonical ticker, with a CI test asserting `parse(ticker).floor == fixture.floor` — i.e., **the fixture tests the parser's metadata extraction, not the scorer's observation→outcome binding**. Four scripts wired, timers with `OnFailure=` pagers, doctor showing INSTRUMENTED on every domain (satisfied by form-4 partition checks, per finding (a) above). Three specific "looks correct, isn't" details:

1. `check_venue_agreement.py` compares the ledger's recorded outcome against a venue record that was *cached by the same settlement pipeline at settlement time* — because settled markets expire in 2–3 months, caching is the only way to sample old contracts. The "independent" anchor is now the pipeline's own fetch. Green, and self-anchored.
2. UNKNOWN is implemented as a log line with exit 0, so the three-state requirement degrades to two states in every downstream consumer (CI, pager, doctor). "A fetch failure is UNKNOWN, never PASS" is stated for 1.3 only; nothing specifies exit codes or how doctor renders UNKNOWN, so it will render as healthy.
3. To satisfy 1.1's "passes after quarantine," the operator adds `AND NOT quarantined` inside `check_ladder_partition.py` — the exact erasure pattern the CONSEQUENCES section prohibits, forced by the acceptance criterion (finding (a), second item).

**Fix:** acceptance criteria must name the assertion each fixture makes (observation input at boundary values → expected outcome per the rule's comparator and rounding), specify UNKNOWN's exit code and doctor rendering, and prohibit quarantine-filtering inside checks.

---

## (d) Where the prescription contradicts the stated architecture

1. **Append-only ledger + forward-read-guard quarantine vs. "passes after the contaminated rows are quarantined" (1.1).** Quarantine cannot make a seeing check pass, and the poisoned points already baked into performance series survive it. The plan treats quarantine as if it retroactively cleans history; the architecture says it does not. The rebuild — the only mechanism that actually repairs the series — is never scheduled.
2. **2–3 month venue retention vs. form 2 as "the only event-shaped form that can establish identity."** The identity form's evidence expires before it may be needed. Concretely: a venue redesign of settlement semantics older than the window is permanently unverifiable — the ADR's own escalation ("The response is to go read the venue") is impossible to execute for any market family whose last settlement is >3 months old, which for seasonal domains (CPI, weather off-season — the ADR's own "off-season domain" case) is the norm. The plan pins fixtures for *canonical tickers per domain*, but a venue that redesigns rules mid-off-season leaves nothing to diff against when the season resumes.
3. **Solo operator vs. human adjudication as the control.** "A drift alarm means 'go review the fixture', never 'edit it until green'" installs a human-in-the-loop gate in a system with one human, paged at 3am, over ~500 units. The ADR's own concession that "a failing reality-contact assertion is not automatically a code bug" hands the fatigued operator a legitimate escape hatch to treat every alarm as venue-drift and edit the fixture. The failure mode the rule guards against is the solo operator's path of least resistance, and nothing structural (e.g., a second reviewer, a mandatory diff-of-fixture-against-current-venue-record before merge) blocks it.
4. **"Run on a schedule against live data" (DECISION) vs. frozen-fixture CI (CONSEQUENCES).** Stated above; the decision text was left unamended after the revision.

---

## Summary

The ranking, the bijection-invariance analysis, and the fallback-storm example are right. The document fails on enforcement: its own anchoring precondition — the thing it declares every form void without — has no acceptance criterion anywhere in the PLAN; acceptance 1.1 is unsatisfiable without violating the CONSEQUENCES section; the branch-fixture countermeasure covers rule *topology* while the residual defect class is operand *provenance within the fired branch*; and the doctor/instrumented definition is satisfiable by the form the ADR itself disqualifies. Fix those four and this is a strong ADR.

---

### Kimi

## Verdict

This ADR correctly diagnoses the disease (34,000 code-vs-code tests, zero venue-contact) and then prescribes a regimen whose load-bearing joints contradict the diagnosis, the system's architecture, and the ADR's own stated epistemics. The four-form ordering is sound; the anchoring precondition is the best sentence in the document; and the plan then violates that precondition at the exact point the ADR admits it is blind. Detail below, organized as requested.

---

## (a) False, overstated, or internally contradictory — quoted

**A1 — CRITICAL: The anchoring precondition voids the branch-fixture countermeasure for exactly the branches the countermeasure exists for.**

> "A form only carries information if its predict leg and its realize leg are anchored **independently**… Every form below is void without this."

> "The countermeasure is not another statistic. It is reading `rules_primary` for the branches and pinning a fixture per branch, **including the ones that have never fired**."

A fixture for a branch with zero historical firings cannot be *captured from the venue* — there is nothing to capture. It is fabricated from the operator's reading of the rules text. The scorer is written from the same reading. Both legs of the fixture are anchored in one head; the precondition declares it void; CI reports it green. Worse, the ADR condemns this exact pattern two sections later:

> "A check that returns green on an empty sample… is worse than absent, because it converts 'unknown' into 'verified'."

A pinned fixture for a never-fired branch *is* a green on an empty sample. The ADR's only countermeasure for its admitted blind spot is, by its own criteria, worse than absent. Fix: never-fired branches must report UNKNOWABLE/UNVERIFIED as a standing state, not a pinned fixture; the only honest instrument for them is ingress capture of venue payloads when they do fire (see (d)).

**A2 — HIGH: The plan uses Form 4's green as acceptance evidence, which the decision section explicitly forbids.**

> "Treat it as a fast parser-consistency test, **never as evidence that we settled the venue's event**."

> 1.1: "Acceptance: fails on today's weather history; **passes after the geometry fix lands** and the contaminated rows are quarantined."

A passing partition check after the fix is parser-consistency, not geometry-correctness — the ADR itself notes the identity is invariant under any bijection on the event space. 1.1's acceptance criterion treats green as evidence of correct binding. Only 1.3 (venue agreement) can accept the geometry fix; the plan has it backwards.

**A3 — HIGH: The plan inverts the decision's own ordering.**

> "Wire as a timer with an OnFailure= pager, not a CI check." (1.1, ladder partition — the form the ADR ranks weakest)

> "And with no external fetch it compares our code to our own parser, which is the category of check that missed all seven defects."

Forms 1 and 2 — the only forms the ADR's logic leaves standing — get one-shot acceptance replays and no timer, no schedule, no pager wiring anywhere in the plan. The sole continuous, paging reality-contact instrument the plan builds is the admitted code-vs-parser check. Whatever the decision section says, what will *exist operationally* is a pager attached to the weakest form.

**A4 — HIGH: "Losing to the price you trade against is the signal" is not true in the failure regime that matters.**

> "with the venue's implied probability reported alongside ours. … *Losing to the price you trade against is the signal.*"

The venue's implied probability is evaluated against *our* outcome labels. If the labels are wrong (the defect class this ADR exists to catch), a model trained on those corrupted labels models *our* event and can out-calibrate the market against *our* labels — the signal inverts and provides false comfort. The anchoring precondition already says this ("calibration measures us against us"), but the realize leg doesn't become independent because an independent *predict* leg is "reported alongside." Form 3 is void under the precondition for this system as described (the parser both prices and labels), yet it ships as one of four forms with its overclaim italicized.

**A5 — MEDIUM: "All seven defects entered through code moves" is either vacuous or false, and it carries the CI-over-timer weighting.**

> "That is a false dichotomy: **all seven defects entered through code moves.**"

The codebase context states the parser *never* consulted `strike_type`/`floor_strike`/`cap_strike`/`rules_primary` — an original sin, present from the first commit, not introduced by a move. The ADR's own ice-storm paragraph describes a hard-coded primary station green for eleven months. If "the first commit counts as a code move," the sentence is contentless; if not, it's false. Either way it cannot justify pinning CI fixtures as the primary defense, because a fixture regime only catches *deviations from the fixture* — it says nothing about whether the fixture was right at capture.

**A6 — MEDIUM: "Establish identity" overstates what a rate-limited sample inside a 2–3 month window can do, and the em-dash treats an existential boundary as a cost.**

> "Costs a fetch and is rate-limited, and settled Kalshi markets rotate out after ~2-3 months — **but** it is the only event-shaped form that can establish **identity**"

Rotation isn't a cost; it's a coverage cliff. Form 2's verifiable population decays to zero at the retention boundary, permanently, with no backfill. A sample can *detect* identity mismatch on what it reaches; it cannot "establish" identity over the unsampled and the expired. The document's only non-void event form is also its most fragile, and the ADR never reconciles this.

**A7 — MEDIUM: The instrumentedness criterion is satisfiable by the one form blind to the motivating defect class.**

> "Every domain… carries **at least one** assertion whose truth depends on the venue" + "A domain with no reality-contact assertion is **not considered instrumented**"

Form 1 is explicitly blind to wrong-event defects ("the event, the probability and the settled bit are all perfect"). A domain with only account reconciliation reads INSTRUMENTED in the 1.5 doctor column while being exactly as blind to the seven-defect class as before. The gate measures existence, not class coverage; it should require at least one event-shaped form (2 or 3).

**A8 — MEDIUM: 1.0's acceptance conflates a pipeline test with ledger reconciliation on an append-only ledger.**

> "must flag the multiplier defect on a replay of the affected options rows before #2210 lands, **and pass after**."

The affected rows are immutable. #2210 fixes future bookings; it cannot make already-booked 1/100th-P&L rows reconcile. "Pass after" is only achievable by recomputing a shadow booking with current code (not reconciliation — a fixture test of the fix) or by excluding the rows (quarantine — see A9). As written, the acceptance invites building the former while naming it the latter.

**A9 — CRITICAL: 1.1's acceptance is unimplementable without violating the Consequences section.**

> "Reality-contact checks read **with flagged rows visible** and report exclusions."

> 1.1: "passes after the geometry fix lands **and the contaminated rows are quarantined**."

On the stated architecture, quarantine is a forward read-guard; flagged rows are permanent. If the check reads with flagged rows visible, it fails on today's weather history *forever* and the OnFailure pager pages nightly until the operator adds the standard `AND NOT COALESCE(quarantined,FALSE)` filter to sleep. If it filters, the check has the same blindness as every scoreboard, and each operator quarantine permanently shrinks its population — the ADR's condemned failure mode ("goes green by erasing its own evidence"), relocated one level up and blessed by an acceptance criterion. The document never says which read the check performs; the two sections demand opposite ones.

**A10 — LOW: "Satisfied by construction" contradicts 1.1's "fails on today's weather history."**

> "…the partition identity is satisfied by construction."

If that were true whenever one parser does both legs, 1.1 could not fail on today's data — today's outcomes come from the same broken parser. The truth is narrower (some misreads preserve partitionness, some don't), and the precondition is stated more absolutely than the document's own acceptance criteria allow.

**A11 — MEDIUM: Acceptance-by-confirmation in 1.2/1.3 manufactures hard-coded checks.**

> "must report station CLIMDW and geometry `between`" ; "A correct implementation flags MLB today."

An acceptance criterion that names the required output is met most cheaply by emitting that output. Combined with "the threshold is the thing under test," 1.2 requires tuning a threshold until it flags a known answer — calibrating the instrument to the reading it was built to produce.

---

## (b) A defect of the target class that passes all four forms AND the branch fixtures

**Primary: a defect in a zero-firing branch, with the fixture fabricated per 1.4.** Take the weather rules' source-substitution clause (no report by cutoff → venue settles from a source of its choosing). Zero historical firings. The operator, following 1.4 literally, pins `fixture_substitution.json` with an expected outcome derived from their own reading of the rules — no venue response exists to capture. The scorer implements the same reading. Now run the gates: Form 1 green (no settlements ever occurred in-branch; cash matches); Form 2 green (every settled, fetchable contract is main-branch; geometry fields are identical across branches); Form 3 green; Form 4 green. Branch fixture: green, forever — predict leg and realize leg share one anchor. This is precisely "we compute a different thing than the venue settles," it passes *everything by construction*, and the domain reads INSTRUMENTED the whole time. When the substitution fires, the venue settles from its actual chosen source and the whole book is scored against a different event the day after every check passed. The ADR doesn't merely fail to catch this — 1.4 *pre-approves* it.

**Secondary: cap-boundary inclusivity, which survives even honest, venue-captured fixtures.** Venue settles `floor ≤ x < cap`; we implement `floor ≤ x ≤ cap`. We store floor and cap correctly, so Form 2's strike-geometry comparison is green. Per-branch fixtures probe branch *interiors*, never the boundary (1.4 pins "a fixture per branch," not per boundary). The boundary misassignment maps the outcome to exactly one wrong rung — a bijection on the boundary atoms, which the ADR itself says the partition identity cannot see. Calibration impact at n=125 distinct games is nil. Form 1 sees cash only on the rare print landing exactly on the cap, where a single discrepancy reads as fee/rounding noise inside reconciliation tolerance — and by the time anyone samples that contract, it has rotated out of the API, so Form 2 can never confirm. Every gate green, indefinitely, with a perfectly executed ADR.

---

## (c) What the operator who reports "done" most likely built

**The artifact: `fixtures/venue/kxhighchi.json` — a hand-authored "venue truth" file — and `scripts/check_venue_agreement.py` whose venue leg reads it.**

Genesis, step by step, each step plan-compliant: the operator runs 1.3 "against KXHIGHCHI today." The relevant settled markets are at or past the 2–3 month rotation boundary, or the fetch is rate-limited. Per 1.3, a failed fetch is UNKNOWN — but UNKNOWN is not "done," and the acceptance criterion *names the required output*: station CLIMDW, geometry `between`, disagreeing with the parser. So the operator writes the venue leg from the sweep's notes — which are *our* notes, not the venue's response — commits it ("pin venue-derived fixtures into CI" — the plan told them to), and the check passes acceptance by construction. The timer then runs the same comparison against the committed file forever; the venue leg never moves, so "drift detection" is vacuous, and re-fetch is impossible post-rotation.

The cosmetics are all present: three states, coverage counters, pager wiring, the doctor column reading INSTRUMENTED. What it is: the 34,001st code-vs-code test, with the venue's name on a file the operator wrote in an afternoon. The tells: no raw response body, no `fetched_at`, no payload hash; expected values keyed by ticker in the operator's transcription; the "disagreement" the check reports is between the parser and the parser author's own prior belief. And when the drift alarm fires, "go review the fixture" means the author re-reading their own file.

Runner-up artifact, one line: `check_ladder_partition.py` whose SQL ends with the codebase's standard `AND NOT COALESCE(quarantined,FALSE)` — the only way 1.1's "passes after quarantine" is reachable — converting the reality check into the same blind read as every scoreboard it was built to audit.

---

## (d) Where the prescription contradicts the stated system

**Append-only ledger.** 1.0's "pass after" and 1.1's "passes after quarantine" both assume restorability the ledger doesn't have. Contaminated rows are permanent; no restatement or compensating-entry path is defined. Worse: quarantine is a forward read-guard, so *points already built into a performance series survive it* — and the plan contains **no rebuild step**. 1.2's MLB band is a property of the built series; after the operator quarantines the bad rows (the prescribed remediation), the built series is unchanged, so either 1.2 flags MLB forever (cries wolf, trains alarm-ignore) or reads filtered live ledger and self-erases. The ADR's remediation verb does not act on the artifact the organization actually reads, and its acceptance criteria assume it does.

**Quarantine as forward read-guard.** The Consequences forbid the check from writing `quarantined` because it would "go green by erasing its own evidence." The plan then instructs the *operator* to quarantine to make the check pass (1.1). The erasure pathway survives intact, institutionalized, one level up. The safeguard ("quarantine remains an operator action") is the vulnerability with extra steps.

**Solo operator.** "Coupled by a **reviewed fixture**" — reviewed by whom? The fixture's author, who also wrote the parser and the checks. "A drift alarm means 'go review the fixture'" is self-review of a self-capture. Every alarm surface the plan adds — OnFailure pager, absence-of-run, drift, NOT INSTRUMENTED — routes to the same single head, with no attention budget, no escalation path, and an unspecified policy on whether UNKNOWN pages. With Kalshi rate limits and dozens of domains, steady-state UNKNOWN is likely; if UNKNOWN pages, fatigue; if it doesn't, a permanently-UNKNOWN check reads INSTRUMENTED in 1.5 (the domain-level column is two-state, contradicting "Three states, never two"). The anchoring precondition demands an independence the org chart cannot supply.

**2–3 month retention.** The design samples-and-refetches against an API that forgets, forfeiting Form 2's entire evidentiary base on a timer — then schedules Form 2 as a one-shot acceptance with no recurring wiring. The stated architecture contains the obvious fix and the ADR never uses it: the ledger is append-only, so **append the venue's raw settlement payload and `rules_primary` at settle time** (or trade time), with hash and timestamp. Form 2 then becomes a local join, immune to rotation forever, and fixtures for never-fired branches become *capturable* on first firing instead of fabricated in advance. That this prescription is absent — while rotation is waved through as a "cost" — is the deepest mismatch between the document and the system it governs.

---

## What survives

The anchoring precondition, the three-state requirement, absence-of-run alarming, and the read-only/visible-quarantine rule are all correct and worth keeping. But as written: the countermeasure for the admitted blind spot is void by the ADR's own precondition (A1); the two acceptance criteria that operationalize remediation are unimplementable without violating the consequences section (A8/A9); the plan wires the weakest form as the only pager (A3); and the most likely delivered artifact is a self-authored "venue truth" file that reconstitutes the code-vs-code regime under venue branding (c). This should not ship as-is. The minimal repairs: ingress capture of venue payloads into the append-only ledger; never-fired branches reported as a standing UNVERIFIED state, not fixtures; event-shaped coverage required for INSTRUMENTED; acceptance criteria that specify *method* (hand-verified sample comparison) rather than required outputs.

---

### Mistral

Here’s a structured, adversarial review of the ADR, focusing on refutation, concrete defects, likely misimplementations, and contradictions with the stated architecture:

---

### **(a) False/Overstated/Contradictory Claims**
**Quote**: *"All four are retrospective, so they are blind to the unexercised branches of the settlement rule [...] The countermeasure is [...] pinning a fixture per branch, including the ones that have never fired."*
**Problem**:
- The ADR claims branch fixtures are the countermeasure to unexercised branches, but **fixtures are also retrospective** (they encode *past* observations of `rules_primary`). A branch that has *never fired* has no fixture to pin. The prescription contradicts itself: you cannot pin a fixture for a branch with zero historical firings because no data exists to derive it.
- **Severity**: **CRITICAL** (undermines the entire countermeasure for the stated blind spot).

**Quote**: *"A domain with no reality-contact assertion is not considered instrumented, regardless of its test count."*
**Problem**:
- This is **internally contradictory** with the acceptance criteria. The plan requires *four* forms (1.0–1.4), but the definition of "instrumented" implies *any one* suffices. If a domain only implements the ladder partition check (1.1), does it count as instrumented? The ADR doesn’t say.
- **Severity**: **HIGH** (ambiguity in compliance).

**Quote**: *"Checks are read-only and must see quarantined rows."*
**Problem**:
- The architecture states quarantine is a **forward read-guard** (`AND NOT COALESCE(quarantined,FALSE)`), meaning *all* reads (including checks) exclude quarantined rows by default. The ADR demands checks *see* quarantined rows, but this requires **overriding the system-wide guard**, which is not described. This is a direct contradiction.
- **Severity**: **CRITICAL** (unimplementable as written).

---

### **(b) Concrete Defect That Passes All Checks**
**Defect**: A contract’s `rules_primary` specifies a **fallback station** (e.g., `CLIMDW` → `CLIMBACKUP`), but the parser hardcodes `CLIMDW` and ignores the fallback. The venue later settles from `CLIMBACKUP` due to an outage.
**Why it passes all checks**:
1. **Account reconciliation (1.0)**: P&L is computed correctly *for the hardcoded station*, so the venue’s statement matches (the venue’s P&L is for `CLIMBACKUP`, but the parser’s P&L is for `CLIMDW`—both are internally consistent).
2. **Sampled agreement (1.3)**: The check compares *our recorded outcome* (for `CLIMDW`) to the venue’s `rules_primary` (which lists `CLIMDW` as primary). The check passes because it doesn’t validate the *fallback branch*.
3. **Calibration bands (1.2)**: The model’s predictions are calibrated to `CLIMDW` data, and the venue’s implied probability is also for `CLIMDW` (since the fallback hasn’t fired yet). No discrepancy.
4. **Structural identities (1.1)**: The ladder partition holds (sums to 1, monotone) because the *shape* is correct, even though the *binding* (station) is wrong.
5. **Branch fixtures (1.4)**: If the fallback branch has never fired, there is **no fixture to pin** (per (a)), so this check is vacuously green.

**Severity**: **CRITICAL** (exactly the class of defect the ADR claims to catch, but misses).

---

### **(c) Operator Implements Plan Literally: What They Build That Looks Correct but Isn’t**
**Artifact**: The `check_venue_agreement.py` (1.3) script.
**What they likely build**:
- A script that **samples settled contracts from the ledger**, fetches the venue’s record for those contracts, and compares `outcome`, `strike_type`, etc.
- **Flaw**: The script **only checks contracts that exist in the ledger**, which are already filtered by the parser’s logic. If the parser *drops contracts with fallback stations* (e.g., because it doesn’t recognize `rules_primary` branches), those contracts are **never in the ledger**, so the check never sees them. The operator reports "done" because the script passes for all sampled contracts, but it’s **silent on missing contracts**.
- **Consequence**: The check is **blind to entire classes of contracts** (e.g., those with fallback stations) because they’re excluded upstream.

**Severity**: **HIGH** (false sense of coverage).

---

### **(d) Prescription Contradicts the System Architecture**
**Contradiction 1**: **Quarantine as forward read-guard vs. checks seeing quarantined rows**
- The system enforces `AND NOT COALESCE(quarantined,FALSE)` on *all* reads, but the ADR demands checks see quarantined rows. This requires **disabling the guard for checks**, which:
  - Violates the "append-only ledger" principle (checks would need a special read path).
  - Creates a **second class of reads** (checks vs. everything else), adding complexity and risk of inconsistency.
- **Severity**: **CRITICAL** (architecturally infeasible).

**Contradiction 2**: **Settled market retention (2-3 months) vs. sampled agreement (1.3)**
- The ADR prescribes sampling settled contracts for venue agreement, but Kalshi markets **leave the API after ~2-3 months**. For a domain like CPI (12 settlements/year), the check will **fail to fetch** for older contracts, forcing it to return `UNKNOWN` (per 1.3’s acceptance criteria). This means:
  - The check **cannot achieve full coverage** for any domain with long-tailed settlements.
  - The operator must **manually archive venue data** to avoid `UNKNOWN` states, but the ADR doesn’t prescribe this.
- **Severity**: **HIGH** (unworkable for slow-moving domains).

**Contradiction 3**: **Branch fixtures (1.4) vs. solo operator**
- The ADR assumes branch fixtures can be pinned for "all branches of `rules_primary`," but:
  - A **solo operator** cannot observe branches that require external events (e.g., a station outage). They have no way to know `CLIMBACKUP` exists unless it fires.
  - The venue’s API may not expose fallback branches proactively (e.g., `rules_primary` might only list the primary station until the fallback is needed).
- **Severity**: **MEDIUM** (impractical for solo operator).

---

### **Additional Issues**
1. **Acceptance Criteria for 1.3 is Self-Referential**
   - The acceptance criterion for `check_venue_agreement.py` says it must "disagree with what the parser records" for `KXHIGHCHI`. But if the parser is *already wrong*, the check’s disagreement is **circular**—it’s not testing the check, it’s testing the parser’s known defect.
   - **Severity**: **MEDIUM** (poor test design).

2. **No Prescription for Handling `UNKNOWN` States**
   - The ADR says a check returning `PASS` on empty/stale data is "worse than absent," but doesn’t specify how to **propagate `UNKNOWN`** to downstream systems (e.g., dashboards, alerts). This risks `UNKNOWN` being treated as `PASS`.
   - **Severity**: **HIGH** (silent failures).

3. **"Deduplicate by contract first" (1.1) is Underspecified**
   - The ladder partition check must deduplicate by contract, but the ADR doesn’t say **how to handle contracts with multiple strike geometries** (e.g., a ladder with both `>= x` and `<= y` strikes). If deduplication is done naively (e.g., by contract ID), the check might miss **per-strike errors**.
   - **Severity**: **MEDIUM** (ambiguity in implementation).

---

### **What’s Good**
- The **anchoring precondition** (independent predict/realize legs) is correctly identified as critical.
- The **ordering of checks by identifiability** (payoff > event identity > calibration > shape) is sound.
- The **three-state reporting** (pass/fail/insufficient) is a strong requirement.
- The **explicit rejection of auto-adjusting thresholds** is correct.

---

### **Summary of Critical Flaws**
| Issue | Severity | Fix |
|-------|----------|-----|
| Branch fixtures cannot cover unfired branches | CRITICAL | Replace with **proactive parsing of `rules_primary`** to extract all possible branches, even if unfired. |
| Quarantine read-guard contradicts check requirements | CRITICAL | Clarify that checks **must use a separate read path** that bypasses the guard, or accept that checks cannot see quarantined rows. |
| Defect class (fallback station) passes all checks | CRITICAL | Add a **fifth form**: validate that *all* `rules_primary` branches are parsed, not just the primary. |
| Settled market retention breaks sampled agreement | HIGH | Require **archival of venue data** for all settled contracts, or accept `UNKNOWN` for old contracts. |
| `check_venue_agreement.py` silent on missing contracts | HIGH | Require the check to **compare the set of contracts in the ledger vs. the venue**, not just sampled rows. |

**Final Verdict**: The ADR is **architecturally unsound** in its current form. It correctly identifies the problem space but prescribes solutions that **contradict the system’s constraints** or **fail to cover the stated defect class**. The most likely outcome of literal implementation is a **false sense of safety** while critical defects (e.g., fallback stations) remain undetected.

---


---
*Claude Code reviews natively — reconcile these with your own analysis.*
