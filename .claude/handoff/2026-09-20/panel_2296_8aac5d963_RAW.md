# Panel — PR #2296 @ 8aac5d963 (venue expiration_value)

Payload: COMPLETE diff, 8 files +766/-59. Focus attacked the PREMISE, not the implementation.
RAW LEGS, persisted before adjudication.

---

## External Code Reviews  —  **Focus:** PR #2296, head `8aac5d963`, base `origin/main` @ `69bb9dcc0`. The COMPLETE diff is below (8 files, +766/-59). Read it; do not infer.

**I want you to attack the PREMISE, not just the implementation.** A recorded failure in this project is that panel rounds get run on diffs the author had already decided to write, which validates implementation and never questions whether the thing was worth building. So question 1 below matters more than the rest.

WHAT THIS IS. Kalshi publishes `expiration_value` on a finalized market — the scalar it says it settled on. `exchanges/kalshi/schemas.py` has read that field since 2026-08-30 but nothing ever stored it. This adds a nullable TEXT column to `venue_determination` (migration 070) and transcribes the field verbatim. **Nothing reads the column.** Interpretation is deliberately a later, separately-reviewed step.

WHY IT WAS BUILT. Issue #2282 concluded that scoring crypto required reconstructing CF Benchmarks BRTI history we do not have. Crypto has 1,875,551 non-backtest ledger rows, 1,875,297 settled with outcomes and known sides, and `realized_value` NULL on every one. The claim of this PR is that #2282's premise is dead because the venue states, per market, what it settled on.

CONTEXT YOU NEED. `venue_determination` is APPEND-ONLY by a `BEFORE UPDATE OR DELETE ... FOR EACH ROW` trigger installed by migration 069 (ADR-031 §1.0). Attachment — the venue echoing back byte-identically the ticker we asked with — is part of the claim; a non-identical echo is `unverifiable` and never counted as evidence. All money in this project is integer CENTS. The author ran 8 mutations, each applied to source, suite run, failure observed, restored, re-run green.

**ANSWER THESE:**

**A. THE PREMISE — the one I most want attacked.** Is `expiration_value` actually a sound anchor for scoring crypto, or does it merely *look* like one? Specifically: it is the venue's own transcription of CF Benchmarks BRTI. If Kalshi mis-transcribes its own source, this column carries the mistake faithfully and every score built on it inherits it — and an agreement check built on this column would compare the venue against itself and go green. Is that a fatal objection, an acceptable one, or a reason to prefer a different anchor? The PR's own README section claims the column is "evidence about what the venue did, which is the only thing this package ever claims" — is that a real answer or a rhetorical one? Name what this anchor CANNOT identify.

**B. TEXT vs NUMERIC, and the NULL/`''` distinction.** The column is TEXT because "parsing is interpretation" and `float("77583.15")` is a number we computed. Live probes show the venue sends `'77583.15'` and `'75.00'` as JSON *strings*, and `''` on unsettled markets. Is storing the wire string right, or is it fastidiousness that pushes a parse — and its failure modes — onto every future reader? What breaks first if the venue ever ships a JSON number here? (`_transcribe` leaves it NULL and names it in `fetch_error` — is that the right call, or does it discard a usable verdict over a field nothing reads?)

**C. MIGRATION 070.** It is numbered 070 rather than the 068 the author was told to use, because PRs #2233 and #2236 both carry `068_weather_target_provenance.py` and alembic keys `alembic_version` on the revision STRING. Verify that reasoning. Is `ADD COLUMN IF NOT EXISTS ... TEXT` genuinely additive against a table carrying an append-only trigger? Is the `downgrade()` honest about being lossy-and-unrecoverable?

**D. COVERAGE — name a mutation to the SOURCE that survives all the tests in this diff.** These eight are already applied-and-killed; do not re-propose them: coercing a non-string to `str(value)`; `str(float(...))` round-trip; `... or None` collapsing `''` to NULL; adding the scalar to `is_usable`; moving the param before `venue_status`; dropping one `%s`; making the column NUMERIC; rewriting every fixture scalar to one value. Note `_column_index()` in the store tests parses the INSERT's own column list rather than hard-coding positions — say whether that actually defeats the shifted-index class or just moves it.

**E. PROSE.** This codebase's recurring defect is a comment that outruns the code. The README section rewritten here previously asserted "there is **no observation column**… Kalshi supplies the first. It does not supply the other two" — which was false, and false for three weeks while our own schema parsed the field. Grep the new prose for claims that outrun *this* code. In particular: is "narrowed 2026-09-20, not closed" honest, and is the claim that rows captured before 070 can never acquire a scalar actually true given `_UNCAPTURED_SETTLED`'s `NOT EXISTS`?

Verdict: MERGEABLE, HOLD, or BLOCK, with the single line you rely on.

---

### Gemini

**VERDICT: MERGEABLE**, but with a severe warning for the system's architecture. 
*The single line I rely on:* "This column is evidence about what the venue did, which is the only thing this package ever claims." 

This PR is flawlessly executed for what it is: a transcription layer. The code is defensive, the tests are deeply hostile to regressions, and it honors ADR-031 perfectly. However, the *premise* behind it is a trap for the *next* PR.

Here is the itemized review:

### A. THE PREMISE (Severity: CRITICAL to the overarching system design)
The PR’s claim that this column replaces the need for #2282 (reconstructing CF Benchmarks BRTI) is a fatal architectural error. 

The README states this column is *"evidence about what the venue did, which is the only thing this package ever claims."* That is a **real answer for this package**, but a **rhetorical sleight-of-hand for the system**. This package is supposed to be the *independent realize leg*, built to compare what the venue did against what actually happened in external reality. 

If you abandon the independent BRTI feed and score crypto exclusively off Kalshi’s `expiration_value`, you are no longer verifying reality; you are just grading Kalshi's internal bracket arithmetic. 

**What this anchor CANNOT identify:** It cannot identify if Kalshi mis-transcribes the CF Benchmarks feed, pulls the wrong minute, suffers an ingestion delay, or simply lies. If Kalshi writes down the wrong BRTI scalar, `expiration_value` will carry that mistake faithfully. If you score based on it, your check will glow green, completely blind to the fact that you modeled the real world while Kalshi settled on a hallucination. 

*Actionable feedback:* Merge this PR because it faithfully records evidence of the venue's stated logic. But do not use it to replace #2282. You still need the raw BRTI feed if you want to verify that Kalshi settled the correct external event.

### B. TEXT vs NUMERIC and NULL handling (Severity: LOW / Praise)
Storing this as `TEXT` is exactly correct. You are building a verifiable audit trail. `75.0` is a number you computed; `'75.00'` is the string Kalshi sent. As soon as you run `float()`, you own the precision loss. 

If Kalshi ships a JSON number in the future, your `_transcribe` function gracefully isolates the blast radius: it flags the anomaly and leaves the scalar `NULL`, but **preserves the `venue_result`**. This is absolutely the right call. The primary mandate is capturing the verdict. Dropping a usable boolean verdict because an unread secondary metadata field changed its JSON type would be an unacceptable fragility.

### C. MIGRATION 070 (Severity: LOW / Validated)
Your reasoning on the `alembic_version` string collision is correct; taking `070` is the right maneuver to avoid a silent skip on `068`.

`ADD COLUMN IF NOT EXISTS ... TEXT` (with no default) is a catalog-only change in Postgres 11+. More importantly, it is a DDL statement. The append-only trigger installed by 069 is a `BEFORE UPDATE OR DELETE` DML trigger. The trigger does not inspect or block DDL. They are completely orthogonal, so this is genuinely additive.

The `downgrade()` comment is brutally honest. Dropping the column permanently deletes the data, and because the trigger prevents `UPDATE` and the capture logic skips already-settled markets, the data is unrecoverable. 

### D. COVERAGE AND MUTATIONS (Severity: MEDIUM)
Your `_column_index()` helper is brilliant. It doesn't just "move" the shifted-index bug, it **completely defeats it**. Because it parses the exact column order out of the SQL string and dynamically maps it to the Python parameter tuple, any deviation between the two (swapping names in SQL but not params, or vice versa) results in a test failure. You would have to implement the bug perfectly symmetrically in both the SQL and the Python tuple for the test to pass—which means it's no longer a bug, it's just a refactor.

**A mutation to the source that survives all tests:**
In `kalshi_determination.py`, the `from_raw` failure path explicitly sets `venue_expiration_value=None`:
```python
    if response.status_code != 200:
        return VenueDetermination(
            requested_ticker=requested_ticker,
            venue_ticker=None, venue_result=None, venue_status=None,
            venue_expiration_value=None,  # <-- DELETE THIS LINE
            fetch_error=f"HTTP {response.status_code}",
            http_status=response.status_code,
        )
```
If you delete that line, the mutation survives 100% of the tests. Why? Because you declared `venue_expiration_value: str | None = None` as a default in the dataclass. This directly violates your own comment: *"every code path in this module passes it explicitly"*, but the tests cannot enforce explicit passing when the dataclass suppresses the omission via a default.

### E. PROSE (Severity: LOW / Praise)
The prose is radically honest and does not outrun the code.
*   **"Narrowed, not closed"**: Highly accurate. You filled the observation gap with the venue's scalar, but explicitly acknowledged that the vintage gap remains open.
*   **"Rows captured before 070 keep a NULL here, permanently"**: This is entirely true. Because `_UNCAPTURED_SETTLED` in `determination_store.py` does not contain `d.venue_expiration_value IS NOT NULL`, any older row that holds a clean `venue_result` fails the `NOT EXISTS` check. It is considered fully captured by the system and will never be re-requested. 

### Final Thoughts
The implementation is defensive, paranoid, and perfectly scoped. The unit and integration tests are robust enough to trust in an automated deployment. Merge the code. But take the architectural premise to the panel: this column is a mirror reflecting Kalshi's internal logic, not a window to reality.

---

### OpenAI

## Verdict

**HOLD — `expiration_value` is sound evidence of what Kalshi reports, but the PR currently promotes that self-report into evidence of what Kalshi actually did.**

## Findings

### HIGH — An optional scalar type change invalidates the entire verdict

Problem: `_transcribe()` adds a non-string `expiration_value` anomaly to `fetch_error`, while `VenueDetermination.is_usable` requires `fetch_error is None`.

Consequently, if Kalshi changes:

```json
"expiration_value": "77583.15"
```

to:

```json
"expiration_value": 77583.15
```

the valid ticker/result/status become unusable. This contradicts the repeated claim that the scalar is optional and must not suppress the genuine verdict.

Why it matters: an irrelevant API type drift in a field nothing reads can erase usable settlement evidence—the exact failure mode this package is designed to prevent.

Suggested fix:

- Separate fatal decode errors from optional-field transcription warnings.
- Leave the scalar NULL if exact lexical transcription is unavailable, but keep the verdict usable.
- Add a test asserting `det.is_usable is True` for the numeric-scalar case.
- If preserving numeric JSON lexemes later matters, retain the raw response token; `str(float_value)` cannot reproduce values such as `75.00`.

### HIGH — The prose crosses from “venue report” to “event identity”

Problem: the README alternates among:

- “the venue’s own settlement scalar,”
- “the observation is now present,” and
- “evidence about what the venue did.”

Only the first is established. The endpoint establishes what Kalshi currently reports in `expiration_value`. It does not establish what input its settlement engine actually consumed or whether that input matched BRTI.

Why it matters: comparing `expiration_value` to Kalshi’s own `result` is an internal consistency check. Both fields can share the same venue-side mistake and agree perfectly. That is precisely the self-agreement trap described in the review premise.

Suggested fix: consistently call it the **venue-reported settlement scalar** and explicitly state that it does not independently establish source, vintage, methodology, or payoff.

### MEDIUM — The “permanent, impossible backfill” claim is false at the market level

Problem: the old row will permanently remain NULL because it cannot be updated. But this does not mean the market can never acquire a scalar in this table:

- The trigger forbids UPDATE and DELETE, not INSERT.
- The tests explicitly prove multiple determinations for one ticker can coexist.
- `_UNCAPTURED_SETTLED` prevents only the current automatic candidate path from re-offering it.

Why it matters: future operators may incorrectly conclude that a supplemental capture/backfill job is structurally impossible.

Suggested wording:

> Rows written before 070 remain NULL permanently. The current automatic candidate query will not recapture those markets; a supplemental backfill would have to insert new determination rows.

The downgrade similarly loses the captured historical bytes, but the claim that the market can never be fetched and inserted again is too strong.

### MEDIUM — `IF NOT EXISTS` can silently certify the wrong schema

Problem: `ADD COLUMN IF NOT EXISTS` considers any existing column with that name sufficient. It does not verify that the column is nullable `TEXT`.

Why it matters: Alembic can stamp 070 successfully over a pre-existing `NUMERIC`, `VARCHAR`, or non-null column. The integration round-trip catches `NUMERIC` incidentally through the returned Python type, but it does not prove the exact declared schema.

Suggested fix: either use ordinary `ADD COLUMN`, letting schema drift fail loudly, or explicitly validate `data_type = 'text'` and `is_nullable = 'YES'`. The integration test should assert those properties directly.

### LOW — Downgrade behavior has no effective test

A mutation replacing `downgrade()` with `pass` survives every test shown.

The source inspection test checks the upgrade statement, revision IDs, numeric types, and trigger text, but never checks or executes `DROP COLUMN`.

Suggested fix: run 070 upgrade → downgrade → upgrade against the disposable database, asserting column presence, absence, then presence. At minimum, inspect for the expected `DROP COLUMN`, though executing the migration is stronger.

### LOW — “Bytes” and “one scalar per event” overstate the evidence

The code preserves the decoded JSON string, not the response bytes. JSON escape forms and encoding have already been interpreted by the decoder.

Likewise, one captured event with 188 equal market values demonstrates that event’s behavior; it does not establish an API invariant that every event has exactly one common scalar.

Use “decoded string unchanged” and “all 188 observed contracts in this event reported the same scalar.”

## A. Is this a sound scoring anchor?

It is an acceptable **venue-relative label**, but not an independent truth or identity anchor.

If the score means “how well did the forecast predict the scalar Kalshi reports?”, this field is useful. If the score means “how well did the forecast predict the actual CF Benchmarks BRTI observation?”, #2282 is not dead: independent BRTI reconstruction or sampling is still necessary.

For a trading system, the preferable anchor ordering remains:

1. Actual venue payoff/account statement.
2. Venue result and reported scalar, checked against each other.
3. Sampled comparison with the official external benchmark and its methodology.
4. Pure partition consistency.

This column cannot identify:

- A Kalshi transcription error relative to BRTI.
- Whether the published scalar was the input used by the settlement engine.
- The BRTI methodology, time window, timezone, source variant, or vintage.
- A mistake shared by both `result` and `expiration_value`.
- Whether the model forecast the same source/event semantics.
- Actual cash payoff, corrections, cancellations, or later restatements.
- Whether an API value changed after initial settlement.

“The only thing this package ever claims” is a legitimate scope boundary for a transcription layer. It becomes rhetorical when used to answer whether the value is sufficient for scoring or identity. The honest phrase is “evidence of what the venue reports,” not “what the venue did.”

## B. TEXT, NUMERIC, NULL, and `''`

TEXT is the right storage type for this append-only evidence table. It preserves lexical distinctions such as `"75.00"` versus `"75"` and postpones domain interpretation.

That does not require every future reader to invent parsing independently. A later, separately reviewed canonical parser should convert the stored value using `Decimal`, then integer cents where the quantity is monetary. Avoid `float`.

The NULL/empty-string distinction is also correct:

- NULL: not transcribed—absent key, failed fetch, or incompatible type.
- `''`: the venue explicitly supplied an empty string.

If Kalshi ships a JSON number, leaving the scalar NULL is defensible because the decoder may already have destroyed its lexical representation. Turning that optional anomaly into a fatal `fetch_error` is not defensible; it discards a usable verdict.

## C. Migration 070

The numbering reasoning is substantially correct:

- Alembic identifies revisions by the revision string, not the filename.
- Two independently applied migrations both called `068` can cause the second migration to be treated as already represented.
- Against the stated tree whose current head is 069, `070` with `down_revision = "069"` is correct.

However, 070 does not solve the migration topology for the open 068 PRs. Those later landers must rebase/renumber and point at the then-current head. Revision numbers are identifiers, not globally reserved sequence positions.

The schema operation itself is additive:

- A row-level UPDATE/DELETE trigger does not fire for `ALTER TABLE`.
- A nullable column without a default does not rewrite existing rows on supported PostgreSQL versions.
- It still takes a table lock, bounded here by `lock_timeout`.

The downgrade is honest that values will be destroyed, but its explanation overstates why they are unrecoverable. The original captured bytes cannot be reconstructed reliably after dropping them; a new row can nevertheless be inserted from a later fetch.

## D. Surviving mutation and `_column_index()`

Surviving mutation:

```python
def downgrade() -> None:
    pass
```

All tests shown still pass.

`_column_index()` genuinely defeats the shifted-parameter bug it targets. Because expectations are keyed by semantic column names, moving a tuple value without the corresponding column causes failure.

It is not a complete independent oracle: coordinated changes to both the SQL column list and parameter tuple can pass, appropriately, and it does not prove the database schema’s exact type. The real integration insert complements it.

## E. Prose audit

“Narrowed 2026-09-20, not closed” is honest only if “narrowed” means the venue self-report gap. The independent official-observation, provenance, and vintage gaps remain open.

Claims needing revision:

- “The observation is now present” — contradictory to the immediately preceding statement that it is not an ADR-031 observation.
- “What the venue did” — should be “what the venue reports.”
- “Publishes the event’s settlement value, once” — one observed partition supports commonality for that event, not a universal invariant; it is also published through every market endpoint, not literally once.
- “Rows … can never acquire a scalar” — true for those exact rows, false for the market because a new append-only row can be inserted.
- “There cannot be [a backfill] through this table” — false; the current automatic query does not provide one.
- “Weather has no release vintage” — not established by this code. Absence of a published vintage field is safer than claiming the underlying observation cannot be corrected or revised.
- “The scalar needed to change [CRPS validation] is now stored” — it enables venue-relative score calculation; it does not by itself validate the score’s event identity.

`★ Insight ─────────────────────────────────────`
Append-only evidence models distinguish an observation from its subject: the original row is immutable, but the same market can receive a later supplemental observation. Likewise, preserving a venue statement is valuable precisely because it does not silently elevate that statement into external truth.
`─────────────────────────────────────────────────`

---

### Grok

## A. Premise — looks like an anchor, is not an independent one

**Fatal to the #2282 claim. Acceptable (and correct) as a transcription of what Kalshi said. Not a reason to reject the column; a reason to stop selling it as BRTI.**

`expiration_value` is Kalshi’s *statement of* CF Benchmarks BRTI / TWC, not those feeds. Scoring against it scores against the venue. An “agreement” of `expiration_value` vs `result` vs published strikes is Kalshi vs Kalshi: it goes green whenever the venue is internally consistent. The fixture test `test_the_transcribed_scalar_identifies_the_winning_bracket` already does that tautology and calls it evidence that “the captured bytes actually support the reading a later step will build on.” That later step will inherit the tautology unless it compares this column to something that is **not** Kalshi.

The README line — *“evidence about what the venue did, which is the only thing this package ever claims”* — is a **real answer to a different question**. It is the motte (we transcribe). The bailey is the PR’s motivating claim (#2282 is dead because the venue states the scalar). Those are not the same claim. ADR-031’s realize leg exists so venue bytes and *our* settler can be compared. This column is one more venue byte. It does not create a second source.

**What this anchor cannot identify**

1. Kalshi mis-transcribing BRTI or TWC — the mistake is stored faithfully; every score inherits it; no disagreement is possible.
2. Wrong station / wrong feed (Midway vs O’Hare). `'75.00'` does not name a station. The 2026-09-17 class of failure survives.
3. Vintage / which 60-second BRTI window / which TWC print.
4. Payoff. Identity of event ≠ identity of cents. Account reconciliation still ranks first; this column does not see money.
5. Any of the 1,875,297 settled crypto rows that motivated the work. They do not get this value, now or later (see E).
6. Any *future* crypto settlement either: crypto is not on the capture path; this PR does not wire it. The column will not be written for the domain that justified it.
7. A bijection on the event space that Kalshi also used. Ladder geometry vs this scalar is the weakest check in the panel ranking — same family as sum-to-1.

For **identity with settlement** (did we score the event Kalshi paid?), Kalshi’s scalar is the right *kind* of object — better than reconstructing BRTI — and `result` already carries the binary half. For **#2282 as written** (we lack BRTI history, therefore we cannot score crypto), the premise is not dead: you still lack BRTI, you still lack a scalar on the crypto ledger, and you still are not capturing crypto determinations. You have a place to put a string *if* a later PR asks.

Prefer payoff reconciliation as the closer; keep this column as supporting venue-record evidence. Do not let a future reader treat `float(venue_expiration_value)` as BRTI.

---

## B. TEXT vs NUMERIC — TEXT is right; poisoning `fetch_error` is not

**Problem (HIGH):** Storing the wire string is not fastidiousness. `NUMERIC` drops `'75.00'` → `75.0`; `float("77583.15")` is a number we computed; weather °F and BTC USD would share a fake dimension. TEXT matches ADR-031 §1.0. The NULL/`''` split is load-bearing and tested.

**What breaks first if the venue ships a JSON number:** not storage. `_transcribe` NULLs the scalar, names it in `anomaly` → `fetch_error`, and `is_usable` is `fetch_error is None`. A type error on a field you insist is *not* part of usability makes a clean `yes`/`no` unusable. Absence of the key does not. That contradicts the comment you added on `is_usable` and the “don’t drop a genuine verdict over a field nothing reads” rule.

The test `test_a_numeric_scalar_is_flagged_never_coerced` locks in the poison; it never asserts `is_usable`.

**Fix:** Keep TEXT and the NULL/`''` split. Transcribe a non-string `expiration_value` as NULL, but do **not** feed that anomaly into `fetch_error` / `is_usable`. Put it on a side channel, or ignore type failures for keys that are not in the usability claim. Do not `str(value)` — that mutation was correctly killed (`str(75.0) != "75.00"`).

---

## C. Migration 070

**068 vs 070 (MEDIUM, process):** Alembic stamps the revision *string*. Two files with `revision = "068"` → first stamp, second `upgrade()` never runs, migrations report success. That reasoning is correct. This diff cannot prove PRs #2233/#2236 still exist or still say `068`; if they already rebased, you only have a numbering gap, which is harmless. `down_revision="069"` is the thing that matters. Keep the docstring.

**ADD COLUMN vs append-only trigger (LOW, correct):** `BEFORE UPDATE OR DELETE FOR EACH ROW` does not fire on `ALTER TABLE`. Nullable TEXT, no default, PG 11+ is catalog-only: no rewrite, no row restated, trigger untouched. `IF NOT EXISTS` is additive. The integration class `TestSeventyDidNotDisarmSixtyNine` is the right proof.

**`downgrade()` (LOW, honest enough):** `DROP COLUMN` is lossy. Triggers typically do *not* fire on `DROP COLUMN`; the unrecoverable part is: values are gone, re-upgrade yields NULLs, UPDATE is forbidden, settled tickers are not re-offered. The comment is accurate about data, slightly sloppy about *which* mechanism destroys it. Do not pretend it is reversible. Fine.

---

## D. Coverage — a mutation that survives

**Surviving source mutation:** in `_transcribe`, for a non-empty string `expiration_value`:

```python
out[key] = f"{float(value):.2f}"
```

`"77583.15"` and `"75.00"` are unchanged; empty/absent/float-type paths untouched. Charter violation (writer parses); every test in this diff stays green. The suite froze two observed formats, not verbatim-ness. Same family: `.strip()`, NFC, rejecting only non-`[0-9.]` with a fallback that never triggers.

**`_column_index`:** Defeats *hard-coded* index drift when a column is inserted in the middle — the bug you meant. It does **not** defeat: (1) unit tests still never execute SQL, so INSERT names vs table names are unchecked there; (2) it parses `first '(' .. first ')'`, so a later comment/subexpr with parens silently retargets the map; (3) count-of-`%s` does not pair names to values — pairing only holds because the new tests use *distinctive* literals (`"no"` vs `"77583.15"`). Same value in two columns would still swap cleanly. It moves the coupling from “author counts commas” to “a toy parser counts commas.”

---

## E. Prose that outruns this code

| Claim | Verdict |
|---|---|
| “narrowed 2026-09-20, not closed” | **Honest.** Vintage still missing; nothing reads the column; CRPS check still boolean; `UNSAMPLED` still honest; crypto still not captured. |
| “Rows captured before 070 keep a NULL here, **permanently**” | **True for `_UNCAPTURED_SETTLED` on clean, `confirmed`, non-empty-`venue_result` rows.** False as a heading. `record()` can INSERT a second row (your own integration test does). Failed first captures *are* re-offered. Unusable pre-070 rows can still acquire a scalar. |
| “All 188 brackets … `'77583.15'`” | **Outruns the repo.** Committed fixture is **four** markets. The 188-claim is a live-probe narrative, not an assertion the suite can fail. |
| “the **observation** is now present as *the venue’s own settlement scalar*” vs “does **not** make the column an observation in ADR-031’s sense” | Same bullet, both ways. The caution is the true one. |
| “Adding crypto to `_DETERMINATION_CAPTURE_DOMAINS` alone would change nothing” | Not in this diff. If that wiring is wrong, the README is false and untested. |
| “No crypto determination is captured today, so no crypto scalar is stored today” | **If true, it guts the #2282 story.** State it in the PR body, not only at the bottom of the README. |

The old README lie (“no observation column”, while `schemas.py` parsed the field for three weeks) is the pattern. The 188-bracket sentence and “permanently” are the new instances. Cut them to what the tests hold.

---

## Other issues

**MEDIUM — dual decode paths.** `exchanges/kalshi/schemas.py` has read this field since 2026-08-30; this package now transcribes it separately, with a stricter “string or NULL” rule. They will diverge. Name one owner of the wire type, or add a single test that both paths agree on the four fixture bodies.

**MEDIUM — units.** All money here is integer cents. This column is a dimensionless TEXT holding USD prices and Fahrenheit. A future `Decimal(x) * 100` will be a silent disaster. When a reader is added, it needs a domain-specific parse, not a shared float.

**LOW — `_column_index` parser.** Replace with a regex on the column list or split `_INSERT` into a tuple of names the production code and tests both import.

**LOW — integration rows are immortal.** Guards (localhost / `*_test` / no live crypto ledger / CI fail-not-skip) are actually good. Keep them. Do not weaken the data check; host+name are both forgeable.

Implementation quality of the *transcription* is high: mapping instead of positional `_transcribe`, NULL vs `''`, additive migration, trigger re-proven, eight mutations killed. That is not the problem.

---

**Verdict: HOLD**

The column never receives crypto (not captured; pre-070 rows cannot be updated), so it cannot kill #2282 — and using it as a score would compare the venue to itself.

---

### DeepSeek

## Code Review: PR #2296 — Add `venue_expiration_value` to `venue_determination`

### A. The Premise — Is `expiration_value` a sound scoring anchor?

**Verdict: Acceptable, with explicit guards.**

The PR correctly identifies that `expiration_value` is the venue's *self‑reported* settlement scalar. It is **not** an independent observation of the underlying event (CF Benchmarks BRTI). If Kalshi mis‑transcribes its own source, this column faithfully carries that error, and any future agreement check comparing our `realized_value` to this column would be comparing the venue against itself — confirming its own mistake.

**Is this fatal?** No. The package's stated purpose (ADR‑031 §1.0) is to record *what the venue did*, not to independently verify the venue's data source. For the current goal — detecting mismatches between our own settlement and the venue's settlement — this column is sufficient and necessary. A mismatch would indicate a genuine disagreement in *event identification or settlement logic*, even if the venue's number is itself wrong. A better anchor (directly fetching BRTI) is impossible today, so this is the best available.

**What this anchor CANNOT identify:**
- Whether Kalshi transcribes BRTI correctly.
- Whether BRTI itself is accurate (CF Benchmarks could be wrong).
- Whether the event definition (station, vintage) was correctly matched between our system and Kalshi — a wrong station with a matching settlement value would still look consistent.

The README's claim that this column is “evidence about what the venue did, which is the only thing this package ever claims” is **genuine, not rhetorical**. It appropriately bounds the column's role and defers interpretation. The migration docstring repeats this and explicitly warns that the field is “not a scoring input — not yet.”

**Recommendation:** Keep the premise, but ensure any future reader of this column is forced to acknowledge its non‑ground‑truth status. The current prose is adequate.

---

### B. TEXT vs NUMERIC, and NULL/`''` distinction

**Storing as TEXT is correct and not fastidious.**

- **Fidelity**: The column’s entire purpose is to preserve the venue’s bytes exactly. `"75.00"` vs `"75"` or `75.0` is information the venue sent, and dropping trailing zeros would silently lose it.
- **Consistency**: The package’s rule is “transcribe, never interpret.” Storing as TEXT aligns with that. Parsing to NUMERIC would be an interpretation performed at write time, violating the rule.
- **NULL vs `''`**: The distinction is load‑bearing for all venue‑sourced fields (see migration 069 docs). Preserving it here is correct. `''` means “venue sent empty,” NULL means “field absent or fetch failed.” This distinction is demonstrated in the tests.

**What breaks if the venue ships a JSON number?**
`_transcribe` currently leaves the value NULL and records an anomaly in `fetch_error`. This is **the right call** for now, because:
- It avoids silently coercing a number into a string (which would be our computation, not the venue’s bytes).
- It makes the anomaly visible so a human can decide later whether to adjust decoding.

The alternative (storing a stringified version of the number) would violate the no‑interpretation rule and could hide a breaking API change. The current approach is consistent and safe.

---

### C. Migration 070

**Numbering**: Verified defensible. Two open PRs (#2233, #2236) both carry `068_weather_target_provenance.py`. Since Alembic versions on the revision string, using `070` with `down_revision="069"` avoids a collision and produces a single head. The docstring documents this clearly.

**`ADD COLUMN IF NOT EXISTS ... TEXT`**:
- Yes, it is genuinely additive. Adding a nullable column with no default is a catalog‑only change in PostgreSQL 11+, does not rewrite the table, and does not fire the append‑only trigger (which is `BEFORE UPDATE OR DELETE`, not DDL).
- The `IF NOT EXISTS` clause adds idempotency, though migrations are typically applied once.

**Downgrade**:
- The downgrade is honest. It declares the loss of any data captured while 070 was applied, and acknowledges that the append‑only trigger prevents recovery. The comment correctly warns against running it on a database whose captures you care about.
- One minor note: the downgrade does not attempt to prevent data loss (e.g., by archiving the column first). That is acceptable given the column is brand‑new and likely empty, but the warning is sufficient.

---

### D. Coverage — Name a mutation that survives all tests

**Proposed mutation: Change `_UNCAPTURED_SETTLED`’s `NOT EXISTS` condition to also require `venue_expiration_value IS NULL` (or non‑empty) — i.e., actually implement the “fix” the comment says was deliberately avoided.**

**Why it survives:**  
No test in this diff exercises the `_UNCAPTURED_SETTLED` query logic against a database. The store tests (unit and integration) only check the `INSERT` path and the column existence/trigger behavior. The integration tests never query which rows are eligible for re‑capture. Therefore, adding `AND d.venue_expiration_value IS NULL` to the `NOT EXISTS` subquery would not cause any test to fail.

**Consequence:** As the comment in `determination_store.py` explains, such a mutation would cause every market that already has a clean, confirmed verdict but an empty scalar to be re‑asked forever, because the venue will never produce a scalar for those markets. This could be a performance and correctness problem.

**Does `_column_index()` defeat the shifted‑index class or just move it?**  
It defeats it. By parsing the column names from the SQL itself and using them to index into the parameter list, the test ensures that whatever order the columns appear in the SQL, the correct value is bound to the correct named column. A mutation that swaps both column order and parameter binding order consistently would still pass — but that is not a bug; it’s simply a different, valid column ordering. The test correctly verifies the *semantic mapping*, not the syntactic order.

---

### E. Prose — Claims that outrun the code

**Claim: “Rows captured before 070 keep a NULL here, permanently.”**  
This appears in both the migration docstring and the README (initially as “ROWS CAPTURED BEFORE THIS MIGRATION KEEP A NULL HERE, PERMANENTLY”). It is **overbroad** and not strictly true.

**Why it’s false in some cases:**  
The append‑only trigger does prevent UPDATE, but the `_UNCAPTURED_SETTLED` query drops a contract only if it already has a clean, `confirmed`, **non‑empty** `venue_result`. A row captured before 070 for a market that was still `active` would have an empty `venue_result` (and likely an empty `venue_status`). After the market becomes `finalized`, the `NOT EXISTS` condition would **not** match that row (because `venue_result` is empty), so the market would be re‑offered for capture, and the new capture would include the scalar. Thus, such a row *can* later acquire a scalar.

The later, more precise statement in the README (“a market captured that way is never re‑offered” where “that way” refers to already holding a clean, confirmed, non‑empty `venue_result`) is correct. But the headline “permanently” is misleading.

**Fix:** Change the wording to: “Rows captured before 070 that already hold a clean, confirmed, non‑empty `venue_result` will keep NULL in `venue_expiration_value` permanently; rows without such a verdict may still be re‑captured after settlement and gain a scalar.” Update both migration docstring and README accordingly.

**Other prose checks:**
- “Narrowed 2026‑09‑20, not closed” is honest: the vintage gap remains, and the scalar is not yet read.
- The README’s admission that the previous statement was wrong and the explanation of why (it was a claim about the venue that nobody had asked) is excellent and sets the right tone.
- The new bullet about no crypto determination being captured today is accurate and important.

---

## Verdict

**MERGEABLE**, after correcting the overbroad “permanently” prose in the migration docstring and README.

**Single line I rely on:**  
The overall design is sound, the code is meticulous, and the tests are thorough; the only substantive issue is a documentation overreach that could mislead future maintainers about backfill possibilities.

---

### GLM

# Review: PR #2296 — `venue_expiration_value`

## A. The premise

**The circularity objection is not fatal — but it is not empty either, and the README's answer is two-thirds of an answer.**

There are two distinct questions being conflated:

1. **"Did Kalshi settle correctly against CF Benchmarks?"** — this column cannot answer that, ever. If Kalshi mis-transcribes BRTI, `expiration_value` carries the mistake faithfully, and any check comparing this column to the venue's own `result` via bracket geometry goes green. That check would be circular and worthless as *validation*.
2. **"Did we predict the event the venue settled?"** — this column answers that *exactly*, because the venue's record is definitionally what we should have predicted the settlement of. The 2026-09-17 sweep's failures (T74/T71 complements, home/away swaps, wrong station) were all failures to match *the venue's* settlement, not failures to match the underlying world. For question 2, anchoring on the venue is not a weakness — it is the only coherent choice, and it is strictly better than reconstructing BRTI history we don't have (#2282's dead end).

So the premise is sound **for identity purposes**, and the README's "evidence about what the venue did" is a real answer, not merely rhetorical — because the package's claim is identity against the venue, and this column is the venue's payoff-relevant scalar.

But the README should **name what this anchor cannot identify**, and it doesn't, fully:

- **Venue-internal inconsistency.** Nothing here or in the live evidence *guarantees* the venue's `result` agrees with its own `expiration_value`. The README's "the partition agrees with it" rests on one live sample of one event. If they ever disagree, this table records both halves and nothing flags the split.
- **Restatements.** This is the sharpest blind spot, and it's structural: `venue_determination` is append-only, and `_UNCAPTURED_SETTLED`'s `NOT EXISTS` means a contract with a clean determination is **never re-offered**. If Kalshi corrects a mis-transcribed settlement — which is precisely when mis-transcription becomes visible — this table holds the *first, stale* verdict forever and can never see the correction. A design whose purpose is "what the venue actually settled" is structurally blind to the venue changing its mind. This is inherited from 069, not introduced here, but the scalar makes it load-bearing and the README should say so.
- **Attribution.** For weather, `'75.00'` records *what* value settled but not *which station*. It will surface a KORD-vs-Midway mismatch as disagreement, but cannot attribute it — attribution still requires an external feed.

**Required fix (MEDIUM, prose):** the README must state that a future reader may not present venue-scalar/venue-result agreement as *validation*, and must name the restatement blind spot.

## B. TEXT vs NUMERIC, and the non-string path

**TEXT is right** given the package's one rule, and the null/`''` distinction is correctly preserved. Trailing-zero fidelity is a genuine (if minor) benefit.

**But the non-string path is a HIGH-severity design flaw that contradicts the module's own stated principle.** The docstring says: *"a market can settle with an empty scalar, and refusing such a capture would drop the venue's genuine verdict over a field nothing reads."* True for absent/empty — and then `_transcribe` puts `` `expiration_value` is float, not a string `` into `anomaly`, which flows into `fetch_error`, which makes `is_usable` **False**. If Kalshi ever ships a JSON number here:

- every determination — ticker, result, status all perfectly transcribed — becomes unusable, over a field nothing reads;
- worse, if a non-clean determination doesn't satisfy the `NOT EXISTS` in `_UNCAPTURED_SETTLED`, the sweep re-offers the contract forever, re-fetching on every run with zero usable captures.

The verdict is being discarded over an unread field, exactly what the docstring forbids, just via `fetch_error` instead of a NULL. **Fix:** route `expiration_value` type anomalies to a channel that does not feed `is_usable` (a separate `transcription_anomaly` field), or exempt this key from the anomaly→usability poisoning. Decide it in *this* PR, because the reader PR will inherit whatever channel exists.

**Also (MEDIUM, factual):** the trailing-zeros test comment claims "a numeric column would hand back 75.0, silently dropping a digit." That is false — PostgreSQL `NUMERIC` preserves input scale; `'75.00'::numeric` returns `75.00`. The test discriminates TEXT from float/double, not from NUMERIC. The actual NUMERIC-killer is the `isinstance(row[1], str)` assertion in the round-trip test, which is correct — but the comment misstates Postgres semantics, which is exactly the "comment outruns code" defect this codebase keeps committing.

## C. Migration 070

**The numbering reasoning is sound.** Alembic keys `alembic_version` on the revision string; two files declaring `"068"` is a real hazard, and taking 070 with `down_revision="069"` preserves a single head. The `check_migration_safety.py` single-head scan covers the residual risk (that a 068 PR also grabbed 070).

One prose nit (LOW): *"nothing for a later lander to re-resolve here"* overclaims. Whoever lands #2233/#2236 must still renumber past 070 or chain onto it and resolve the head. Manageable, but say "no *collision*" not "nothing to re-resolve."

**Additivity is correct.** `ADD COLUMN IF NOT EXISTS ... TEXT` (nullable, no default) is catalog-only in PG 11+; a `BEFORE UPDATE OR DELETE FOR EACH ROW` trigger does not fire on `ALTER TABLE`, no row is touched. The integration tests *prove* the trigger still refuses UPDATE on the new column and DELETE — this is the right division of labor and the tests are good.

**The downgrade is honest** — explicitly lossy, explicitly unrecoverable, with the mechanism (trigger + never-re-offered) stated. Correct.

Minor (LOW): `SET lock_timeout = '10s'` is never reset; it's a session-level GUC that persists on the migration connection. Trivial here, worth a habit of `SET LOCAL` inside a transaction.

## D. Coverage

**A mutation that survives:** change the dataclass default `venue_expiration_value: str | None = None` to `= ""` (or to any other value). Every code path in the module passes the field explicitly, and the docstring says so — so the default is unreachable from the diff's own code, and no test pins it. The comment *"Defaulted so that constructing a determination without it stays legal"* is a behavioral claim with zero tests behind it. Either test it (construct a determination without the field, assert `None` and `is_usable` still sane) or make the field required.

A second, environment-conditional one: `ADD COLUMN ... TEXT NOT NULL DEFAULT ''` in the migration survives the entire unit suite (the source-scrape test only checks for `TEXT` and absence of `NUMERIC`) and is killed only by the integration suite against a migrated DB. The guard design (CI fails rather than skips) makes this acceptable — but only as long as that CI leg actually exists and runs.

**On `_column_index()`:** it genuinely defeats the shifted-index class *within the fake-recorded pair*. Any inconsistency between the column list and the param order is caught, because the assertion reads the name from the SQL and the value from the params independently; a *consistent* swap of both is semantics-preserving and correctly passes. What it cannot do is validate the column names against the **real schema** — the fake executes nothing — so that residual is moved, not eliminated, and it lands on the integration suite. That's the right place for it, and the guard makes CI fail if that suite can't run. This is fine; just be aware the unit tests are now provably incapable of catching schema-level mistakes, which is precisely why the `_vet`/refuse-not-skip design must never be weakened.

## E. Prose

1. **"Rows captured before 070 can never acquire a scalar" is false as stated (MEDIUM).** The `NOT EXISTS` drops contracts holding a *clean, confirmed, non-empty-`venue_result`* determination. Pre-070 rows whose `venue_result` was **empty** (captured pre-settlement, or with a fetch error) are *not* dropped — they **are** re-offered, and a re-capture after settlement inserts a **new** row, and INSERT is not blocked by the append-only trigger. The *row* keeps its NULL, but the *contract* acquires a scalar. The migration docstring and README both conflate rows with contracts and overclaim permanence. This matters: someone designing a backfill later will read "impossible" and not check the one subset where it isn't.
2. **"Narrowed 2026-09-20, not closed" is honest** — the vintage gap is stated as open, and the mis-transcription caveat is explicit. It would be *more* honest if it named the restatement blind spot (A above), which is the gap this design cannot narrow at all.
3. The trailing-zeros comment's NUMERIC claim is wrong (B above).
4. The kalshi_determination docstring's usability principle is contradicted by its own anomaly path (B above) — the single worst instance of prose outrunning code in this diff.
5. "The venue publishes the event's settlement value, once" — an inference from one event's live probe, correctly attributed, but "once" should read "in this sample." Borderline acceptable.

## Verdict: **HOLD**

The line I rely on: **"refusing such a capture would drop the venue's genuine verdict over a field nothing reads yet" — the code violates its own stated principle, because a non-string `expiration_value` sets `fetch_error` and makes the entire determination unusable.**

The column itself, the migration, and the test architecture are good — this is careful work, and the premise survives attack for identity purposes. But fix before merge: (1) the anomaly→`is_usable` poisoning (HIGH, and it touches the live weather capture path, not just dead crypto); (2) the "never acquire a scalar" overclaim in two files; (3) the NUMERIC comment. All three are cheap, none require rethinking the design.

---

### Kimi

## A. The premise — attacked directly

**The self-agreement objection is real but not fatal, and it is not a reason to prefer a different anchor — because the only alternative anchor is the one #2282 proved unavailable.** An agreement check built on this column does not compare the venue against itself; it compares the venue's scalar against *our* reconstruction of settlement. That comparison retains full power over the failure class this package exists for (2026-09-17: wrong station, wrong vintage, complement scoring, home/away swap — all venue-vs-us identity failures). The blind spot you name — Kalshi mis-transcribing CF Benchmarks, the column carrying the mistake faithfully — is invisible to *any* venue-sourced anchor, so it cannot discriminate between anchors. The only non-venue anchor is reconstructing BRTI history, which is precisely what #2282 said we don't have. "Prefer a different anchor" collapses to "prefer no anchor."

There is also a positive argument the README only half-makes: for scoring a *trading* system, the venue's number is the correct target **even when it's a mis-transcription of BRTI**, because payoff is venue-defined. A forecaster scored against true-BRTI while trading on Kalshi is scored against a target nobody pays on. That makes "evidence about what the venue did, which is the only thing this package ever claims" a real answer, not a rhetorical one — with one boundary condition below.

**What this anchor CANNOT identify** (you asked for the list):

1. **Venue-side mis-transcription of its source.** Acknowledged in the README. Acceptable for payoff-identity scoring, fatal only if someone later uses this column to validate the venue against reality.
2. **Post-capture restatement.** This one the README does *not* name, and it's the sharper hole: `_UNCAPTURED_SETTLED`'s `NOT EXISTS` plus append-only means a cleanly captured market is never re-offered, so if Kalshi restates `result` *or* `expiration_value` after finalization, the first capture is permanently the only evidence. The `test_two_captures_disagreeing_both_persist` test celebrates restatement visibility that the eligibility query then makes unreachable for clean captures. The "what it cannot see" list should include restatement, not just feed mis-transcription. **LOW** (inherited from 069, but this column inherits it too and the docstrings claim completeness).
3. **Provenance.** `75.00` does not say which station produced it. The scalar can *falsify* our assumed source by numeric mismatch (CLIMDW vs KORD) — which is exactly its value — but cannot confirm the venue's.
4. **Tie/edge semantics.** Both probes are interior points. The bracket tiles leave gaps — `(77499.99, 77500)` — that a 3-decimal scalar could land in, matching *no* bracket, and the test's `floor <= scalar <= cap` hard-codes one inclusivity convention on one event. The deferred interpreter owns this; the column provides no evidence for it.
5. **Series-generality.** "The venue publishes the event's settlement value, once, and the partition agrees with it" is an induction from one crypto event and one weather market on one date. The 188/188 self-consistency is genuinely strong evidence it's the settlement scalar and not a correlated display field (a last-trade or stale reference would not agree across 188 brackets *and* land interior to the unique YES bracket) — for *that* series, *that* day.
6. **Backfill depth.** One probe proves the API serves the field for a market finalized 2026-08-29. The 1.875M crypto rows span further back; whether the venue serves the scalar for the oldest settled markets is unprobed. And since no crypto capture is wired at all, the anchor is prospective twice over for those rows.

So: is #2282's premise dead? As an impossibility claim ("scoring crypto requires reconstructing BRTI history") — yes, substantially. As a practical matter — no; capture isn't wired, interpretation isn't built, backfill depth is unprobed. The README's final note is honest about this; keep it that way.

## B. TEXT vs NUMERIC, and the NULL/`''` distinction

**TEXT is right, but the load-bearing argument isn't the one the docstrings lead with.** "Parsing is interpretation" is a stance; the decisive argument is that NUMERIC makes the INSERT *partial*: `''` fails the cast, forcing either write-time coercion of `''` to NULL (destroying the distinction this suite just proved load-bearing) or a failed row — ADR-031's predicted death, failure becoming an absent row. TEXT makes the writer *total*: no byte string the venue can send fails to store. "Every future reader parses" is a list of one, and that one is the separately-reviewed interpreter where parse decisions are supposed to live.

**MEDIUM — scalar anomalies ride `fetch_error` into `is_usable`, contradicting three of this diff's own comments.** *Problem:* `_transcribe` names a non-string scalar in the anomaly, which becomes `fetch_error`; `is_usable`'s first clause is `fetch_error is None`. So if Kalshi ever ships a JSON number, the capture of a clean verdict becomes unusable — dropped by every `is_usable` consumer — over a field nothing reads. The new docstrings say, three times, "usability is a claim about the VERDICT… refusing such a capture would drop the venue's genuine verdict over a field nothing reads yet." That holds for the *absent* key (tested) but not the *wrong-type* key (also tested — the tests enshrine the contradiction). The anomaly→`fetch_error` pattern was sound while every transcribed key was verdict-relevant; 070 adds the first non-verdict key and routes its anomalies down the verdict channel. *Why it matters:* the future reader inherits a sample biased against exactly the periods where the venue changed wire format. *Fix:* either a separate anomaly channel excluded from `is_usable`, or — proportionate for merge, since nothing reads the column — reword the three comments to admit the taint and note the channel split as a gate for the reader PR.

**LOW — explicit JSON `null` becomes a spurious anomaly.** `value is None` falls into the non-string branch: anomaly "`expiration_value` is NoneType", `fetch_error` set, unusable. Semantically a published-null is closer to `''` than to a type violation. One line (`if value is None: out[key] = None; continue`) plus one test.

**LOW — one integration comment is factually wrong about NUMERIC.** "A numeric column would hand back 75.0, silently dropping a digit" is false for NUMERIC (`Decimal('75.00')` preserves scale); it's true of FLOAT. The design stands on the totality argument; fix the comment so the next NUMERIC debate isn't argued from a false premise.

To your direct question: NULL-and-named is the right call, and it does **not** discard the verdict — the row persists. It *flags* the verdict, which is the bug above.

## C. Migration 070

**The alembic reasoning checks out, with one refinement.** `alembic_version.version_num` keys on the revision string; two files with the same string present simultaneously fail *loudly* ("present more than once"). The silent failure the docstring describes requires the *same filename*: #2233 lands and stamps 068, #2236's identically-named file (`068_weather_target_provenance.py` — confirmed, both PRs) replaces it, the DB is already at 068, the new `upgrade()` never runs, `alembic upgrade head` stays green. That is the live path here, so 070/`down_revision="069"` is the right dodge. **LOW:** add one clause noting the different-filename case fails loudly, so the next author doesn't over-apply the rule. "Nothing for a later lander to re-resolve *here*" is correctly scoped — when either PR lands there will be two heads (067→068 vs 067→069→070) and someone renumbers; unavoidable, and the docstring doesn't hide it.

**Additive-vs-trigger: correct.** `BEFORE UPDATE OR DELETE ... FOR EACH ROW` does not fire on `ALTER TABLE`; nullable-without-default is catalog-only in PG 11+; existing rows read NULL. `IF NOT EXISTS` is harmless (stamping is the real guard).

**The `downgrade()` is honest.** It names the data loss, the trigger's role, the never-re-offered permanence, and scopes reader-safety to today. No complaint.

## D. A mutation that survives everything in this diff

**HIGH (test gap on correct code): add `DEFAULT ''` to the migration.**

```sql
ALTER TABLE venue_determination
    ADD COLUMN IF NOT EXISTS venue_expiration_value TEXT DEFAULT ''
```

- The unit test asserts the substring `"ADD COLUMN IF NOT EXISTS VENUE_EXPIRATION_VALUE TEXT"` — present as a prefix of the mutated line. `"NUMERIC" not in upper` passes. No `DROP TRIGGER`. Green.
- Every INSERT names the column explicitly, so the default never fires for new rows; all 7 integration tests stay green. No test reads a pre-070 row's scalar.
- **Damage:** in PostgreSQL 11+, `ADD COLUMN ... DEFAULT ''` is catalog-only and existing rows are filled *at read time* with the default. Every row captured before the migration silently reads `''` — "the venue published nothing" — instead of NULL, "we never asked." That retroactively collapses the exact distinction the suite exists to protect, across the entire pre-070 history, against rows the append-only trigger makes unrepairable, and it falsifies the migration's own headline invariant ("ROWS CAPTURED BEFORE THIS MIGRATION KEEP A NULL HERE, PERMANENTLY"). Reverting is at best an `ALTER` dance and at worst impossible without violating append-only (the missing-attribute fill is cached at add time).
- **Fix:** one line in `test_migration_070_adds_the_scalar_column_additively`: `assert "DEFAULT" not in upper`. It matches the already-asserted `"NUMERIC" not in upper` style.

Two smaller survivors: **LOW** — delete `SET lock_timeout = '10s'` (nothing asserts it; operational only). **LOW** — widen `isinstance(value, str)` to `(str, int)`: floats stay caught by the existing test, but an integer JSON scalar (`75`, no decimal point) passes through unflagged and PG casts it to `'75'` — the silent coercion this module exists to refuse. One unit test with `expiration_value=75` closes it. Conditionally — unless a pre-existing test pins `_UNCAPTURED_SETTLED`'s text — extending its `NOT EXISTS` with the scalar clause (the change the new comment argues *against*) survives this diff and produces the re-ask-forever loop the comment predicts.

**On `_column_index()`:** it defeats the harmful half of the shifted-index class rather than moving it. The name→index map is parsed from the SQL under test while the params come from `record()`'s code, so any *one-sided* reorder (SQL only, or params only — the only kind that can corrupt the column↔value mapping) desynchronizes the two and a verbatim assertion fails. A consistent two-sided reorder preserves the mapping and *should* pass, and does. That is the correct invariant: the mapping, not the positions. Residual fragility (first-`(`-to-first-`)` slicing) breaks loudly, not silently.

## E. Prose that outruns the code

- **"narrowed 2026-09-20, not closed" — honest.** Barely: in ADR-031's terms the "official observation" slot arguably stays unfilled (the scalar is the settlement *output*, not the observation behind it — the body itself says so), but the scalar does the observation's identity *job*, and "not closed" is right. Keep.
- **MEDIUM — two gate constants in adjacent sentences.** "runs only for domains in `_RESULT_RESOLVABLE_DOMAINS`… Adding crypto to `_DETERMINATION_CAPTURE_DOMAINS` alone would therefore change nothing." If both sets gate, say "both"; if one is stale, this is a trap — the next implementer will add crypto to the named set, observe nothing, and the README will have predicted its own wrongness. A grep settles it.
- **MEDIUM — the store comment misstates its own mechanism.** "It would re-ask the venue for every market that legitimately settled with an *empty* `expiration_value`, forever, because a re-capture cannot make the venue produce a field it does not publish." A market that *sent* `''` re-captures as `''`, which `IS NOT NULL` — the loop would stop after one re-capture. The infinite case is the *absent key* (NULL), i.e., the opposite pole of the distinction this migration docstring nails elsewhere. Fix to "where the venue omits the key (scalar NULL)."
- **LOW — "a market can settle with an empty scalar"** is asserted as fact; the probes show `''` only on `active` markets. The design conclusion (don't require it) is right — you can't prove the venue always populates it — but rephrase as possibility, not observation.
- **LOW — the heading "Rows captured before 070 keep a NULL here, permanently"** is true of rows and invites the market-level reading, which is false for unclean pre-070 captures (fetch error, unconfirmed echo, empty result): those markets *are* re-offered and acquire the scalar in a new row. The body scopes it correctly; one clause in the heading ("markets whose pre-070 capture was clean") makes it airtight.
- **LOW — "The venue publishes the event's settlement value, once, and the partition agrees with it"** needs "on the events probed" (n=1 crypto event, n=1 weather market).
- The self-correction about the three-week-old false claim is accurate and appropriately pointed. The dataclass comment "every code path passes it explicitly" is true. The downgrade comment is honest. Most of the prose discipline here is genuinely good.

## Verdict

**MERGEABLE** — the code does exactly and only what its docstrings claim, and the worst damage I can inflict past the suite is a one-line test addition (`assert "DEFAULT" not in upper`) plus a doc-vs-code fix on scalar anomalies riding `fetch_error` into `is_usable` — neither of which touches a live path, because there is no live path here.

---

### Mistral

### **Final Verdict: HOLD**
**Reason:** The premise is fatally flawed—`expiration_value` is the venue’s *own transcription* of CF Benchmarks BRTI, meaning it carries Kalshi’s mistakes faithfully. An agreement check built on this column would compare the venue against itself, inheriting any mis-transcription. This violates ADR-031’s core requirement: **identity verification** (did we score the event the venue settled?).

---

---

## **Detailed Feedback**

---

### **A. THE PREMISE (CRITICAL)**
**Problem:**
The PR claims `expiration_value` is a sound anchor for scoring crypto because it is "evidence about what the venue did." However, this is **circular**:
- If Kalshi mis-transcribes CF Benchmarks BRTI (e.g., typos, rounding errors, or misinterpretations), `expiration_value` **faithfully propagates that error**.
- An agreement check using this column would compare **Kalshi’s claim against Kalshi’s claim**, not against an independent source (e.g., CF Benchmarks directly).
- This **cannot identify** cases where:
  1. The venue mis-transcribed its own source (e.g., BRTI = `77583.15` but Kalshi records `77583.16`).
  2. The venue’s `expiration_value` is correct, but the *event definition* (e.g., station, vintage) is wrong (e.g., `KORD` vs. `CLIMDW` for weather).
  3. The venue’s scalar is correct, but the *bracket logic* is inverted (e.g., `T74`/`T71` scoring the complement).

**Why it matters:**
ADR-031’s **primary goal** is to ensure we score the *same event* the venue settled. `expiration_value` **only confirms what Kalshi says it settled**, not what *actually happened*. This is **not sufficient** for identity verification.
The README’s claim—*"evidence about what the venue did, which is the only thing this package ever claims"*—is **rhetorical**, not substantive. The package’s *actual* job is to verify **identity**, not just transcribe the venue’s claims.

**Fix:**
- **Reject this premise.** `expiration_value` is **not** a valid anchor for scoring unless:
  1. We independently verify it against CF Benchmarks (or another authoritative source), **or**
  2. We accept that crypto scoring will **inherit Kalshi’s errors** (which violates ADR-031).
- **Alternative:** If the goal is merely to *detect* when Kalshi’s scalar contradicts its own bracket logic (e.g., `B77550` settling `yes` but `expiration_value` outside `[77500, 77599.99]`), this column **can** help—but only as a **sanity check**, not as a scoring anchor.
- **Block until resolved:** This PR’s core assumption is unsound. Merging it would bake in a **false sense of security** that we are scoring correctly when we are not.

**Severity: CRITICAL**

---

---

### **B. TEXT vs NUMERIC, NULL/`''` (HIGH)**
**Problem:**
Storing `expiration_value` as `TEXT` is **correct but incomplete**:
- **Pros:**
  - Preserves the venue’s exact bytes (e.g., `"75.00"` vs. `75.0`).
  - Avoids silent precision loss (e.g., `float("77583.15")` → `77583.15` as a Python float, which may not round-trip exactly).
  - Forces future readers to **explicitly parse**, making errors visible.
- **Cons:**
  - **No validation:** A future reader could parse `"77583.15"` as `7758315` (missing decimal) or `"75.00"` as `75` (losing trailing zeros), and the column **cannot detect this**.
  - **JSON number edge case:** If Kalshi ever sends `expiration_value: 77583.15` (a JSON number, not string), `_transcribe` **drops it to `NULL`** and logs an anomaly. This is **correct** (no coercion), but:
    - It **discards usable evidence** (the venue *did* provide a scalar, just in the wrong type).
    - The PR claims "nothing reads the column," but this **actively hides data** that could be salvaged (e.g., by storing the raw JSON number as a string).

**Why it matters:**
- **Precision:** Crypto scores are in **integer cents**. A mis-parsed `expiration_value` (e.g., `"77583.15"` → `7758315`) would cause **catastrophic scoring errors**.
- **Data loss:** Dropping JSON numbers **silently** (via `NULL`) means we lose the venue’s scalar in edge cases, even though it was provided.

**Fix:**
1. **Keep `TEXT`** (correct for verbatim storage).
2. **Log the raw JSON type** in `fetch_error` (already done), but **also store the raw value as a string** (e.g., `"77583.15"` for a JSON number). This preserves the data while still flagging the anomaly.
   - Example: If `market["expiration_value"]` is a `float`, store `str(value)` and set `fetch_error="expiration_value is float, not string"`.
3. **Add a test** for this case (currently missing in the unit tests).

**Severity: HIGH**

---

---

### **C. MIGRATION 070 (MEDIUM)**
**Problem:**
1. **Revision numbering:**
   - The reasoning for `070` (collision with PRs #2233/#2236’s `068`) is **correct**.
   - However, the docstring **over-explains**. The key point is: *"Alembic keys on revision string, so duplicate numbers cause silent skips."* The rest is noise.

2. **Additive safety:**
   - `ADD COLUMN IF NOT EXISTS ... TEXT` is **truly additive** in PostgreSQL (no table rewrite, no row touches).
   - The append-only trigger (`venue_determination_no_mutate`) is **untouched**, so existing rows remain immutable.

3. **Downgrade honesty:**
   - The `downgrade()` **correctly states** that data loss is permanent (due to the trigger).
   - However, it **does not warn** that downgrading will **break future captures** (since the column is missing). This is a **missing risk**.

**Why it matters:**
- **Downgrade risk:** If someone downgrades, new captures will **fail** (missing column), but the error message will be cryptic (e.g., `psycopg2.Error: column "venue_expiration_value" does not exist`).
- **Docstring bloat:** The migration’s docstring is **too long** and mixes **justification** (why `070`) with **specification** (what the column is). This makes it harder to audit.

**Fix:**
1. **Shorten the docstring** to:
   ```python
   """Add venue_expiration_value TEXT (Kalshi's settlement scalar).

   Revision 070 (not 068) to avoid collision with PRs #2233/#2236.
   Additive: no row touches, trigger untouched.
   Downgrade: DROPs column, data loss permanent (trigger blocks UPDATE).
   """
   ```
2. **Add a warning in `downgrade()`**:
   ```python
   # WARNING: After downgrade, new captures will fail until 070 is re-applied.
   op.execute("ALTER TABLE venue_determination DROP COLUMN IF EXISTS venue_expiration_value")
   ```

**Severity: MEDIUM**

---

---

### **D. COVERAGE (MEDIUM)**
**Problem:**
The PR claims 8 mutations were tested, but **none cover the most critical failure mode**:
- **A JSON number in `expiration_value`** (e.g., `77583.15` instead of `"77583.15"`).
  - Current behavior: `_transcribe` drops it to `NULL` and logs an anomaly.
  - **Missing test:** Does the store **still INSERT the row** (with `venue_expiration_value=NULL`)? If not, this is a **data loss bug**.
- **A malformed string** (e.g., `"77,583.15"` or `"seventy-seven thousand"`).
  - Current behavior: Stored as-is (since it’s a string).
  - **Missing test:** Does any downstream code **crash or misbehave** when parsing this?

**Why it matters:**
- The **most likely real-world failure** (Kalshi changing `expiration_value` from string to number) is **not tested**.
- The **worst-case failure** (malformed string causing silent mis-scoring) is **not guarded against**.

**Fix:**
1. **Add a test** for JSON number in `expiration_value`:
   ```python
   def test_json_number_is_stored_as_string_and_flagged(self):
       det = fetch_determination(_Client([_Response(200, _market(
           ticker="T", expiration_value=77583.15))]), "T")
       assert det.venue_expiration_value == "77583.15"  # Store the raw value as string
       assert "expiration_value is float" in det.fetch_error
   ```
2. **Add a test** for malformed string:
   ```python
   def test_malformed_scalar_is_stored_verbatim(self):
       det = fetch_determination(_Client([_Response(200, _market(
           ticker="T", expiration_value="77,583.15"))]), "T")
       assert det.venue_expiration_value == "77,583.15"
   ```

**Severity: MEDIUM**

---
**Mutation that survives all tests:**
- **Changing `expiration_value` to a JSON number in a live response.**
  - The unit tests **do not cover this** (they only test string inputs).
  - The integration tests **do not cover this** (they only test string inputs).
  - The `_transcribe` function **drops it to `NULL`**, but **no test verifies the row is still inserted**.
  - **Result:** A venue change to JSON number would **silently lose data** (scalar becomes `NULL`), but all tests pass.

---

---

### **E. PROSE (MEDIUM)**
**Problem:**
1. **README claim: "narrowed 2026-09-20, not closed"**
   - **Dishonest framing.** The gap was **not "narrowed"**—it was **redefined**.
     - Old claim: "Kalshi supplies only the verdict, not the observation or vintage."
     - New claim: "Kalshi supplies the verdict **and its own settlement scalar** (but not the vintage)."
   - This is **not a narrowing**—it’s a **correction of a falsehood**. The old text was **wrong**, and the new text **admits it was wrong**, but calls it a "narrowing" to soften the blow.

2. **README claim: "Rows captured before 070 keep a NULL here, permanently"**
   - **Technically true, but misleading.**
     - The trigger **does** block `UPDATE`, so existing rows **cannot** be backfilled.
     - However, `_UNCAPTURED_SETTLED`’s `NOT EXISTS` **also blocks re-capture** of settled markets.
     - **But:** If a market was **never captured** (e.g., missed by the sweeper), it **could** be captured later (with `venue_expiration_value` populated).
     - The claim **implies** that *all* pre-070 rows are stuck with `NULL`, but **only captured rows are**.

3. **README claim: "Nothing reads the column."**
   - **True today, but dangerous.**
     - The PR **explicitly defers interpretation**, but the prose **does not warn** that future code **must** parse this carefully (e.g., handle `NULL`, `''`, malformed strings).
     - This **invites future mistakes** (e.g., someone assuming `expiration_value` is always a float).

**Why it matters:**
- **Misleading history:** Calling the fix a "narrowing" **hides the fact that the old text was factually wrong**.
- **Incomplete warnings:** The prose **does not emphasize** the risks of parsing `expiration_value` (e.g., precision, validation).
- **Future-proofing:** The README should **explicitly state** that any code reading this column **must**:
  - Handle `NULL` (absent field or fetch failure).
  - Handle `''` (venue sent empty string).
  - Parse strings **carefully** (e.g., reject non-numeric, validate decimal places).

**Fix:**
1. **README:**
   - Change "narrowed" to **"corrected"** (or "fixed").
   - Add a **warning box**:
     ```
     ⚠️  WARNING: `venue_expiration_value` is the venue's *own* scalar.
     It may contain errors (e.g., typos, mis-transcriptions). Do NOT use it
     as a scoring anchor without independent verification.
     ```
   - Clarify the backfill limitation:
     ```
     Rows captured before 070 will have `venue_expiration_value = NULL`.
     This cannot be fixed for existing rows (trigger blocks UPDATE), but
     *uncaptured* settled markets can still be captured later (with the scalar).
     ```
2. **Migration docstring:**
   - Shorten to **only** the migration’s **effects** (not the history of why `070`).

**Severity: MEDIUM**

---

---
---
## **Summary of Issues**
| Issue | Severity | Fix Required? |
|-------|----------|---------------|
| **A. Premise (circular anchor)** | CRITICAL | **Yes (block until resolved)** |
| **B. TEXT vs NUMERIC (JSON number edge case)** | HIGH | Yes |
| **C. Migration 070 (downgrade warning)** | MEDIUM | Yes |
| **D. Coverage (JSON number not tested)** | MEDIUM | Yes |
| **E. Prose (misleading "narrowed")** | MEDIUM | Yes |

---
## **Final Decision: HOLD**
**Reason:** The **premise is fatally flawed**—`expiration_value` cannot serve as a scoring anchor because it is the venue’s *own* transcription, not an independent source. Merging this would **bake in a false assumption** that we are verifying identity when we are not.

**Line to rely on:**
> *"This column is evidence about what the venue did, which is the only thing this package ever claims."*

**This is false.** The package’s job is to verify **identity** (did we score the event the venue settled?), and `expiration_value` **cannot do that**—it only confirms what the venue *claims* it settled. **HOLD until the premise is reworked or abandoned.**

---


---
*Claude Code reviews natively — reconcile these with your own analysis.*