# Panel round 2 — PR #2296 @ `ef53b7cc8` (judging the RESPONSE to round 1)

**2 MERGEABLE (Gemini, Kimi) · 5 HOLD (OpenAI, Grok, DeepSeek, GLM, Mistral) · 0 BLOCK.**
**No leg requested a behavioural change.** GLM: *"No behavioral change is requested — which is
itself the measure of how much this round got right."*

> FIDELITY NOTE: round 2's result arrived inline in the task notification rather than as a
> tool-results file (round 1's file is persisted separately as `panel_2296_8aac5d963_RAW.md`).
> This is a structured transcription of every finding with its severity and citation; each leg's
> verdict and "line I rely on" is verbatim.

---

## Convergence table (what I acted on)

| # | finding | legs | verified by me |
|---|---|---|---|
| 1 | `USABILITY_KEYS` is a TRAP: a 5th key silently defaults to the non-usability side | **all 7** | yes |
| 2 | Class docstring "`None` means the key was absent" is now FALSE for the scalar | GLM (blocker) | yes — read it |
| 3 | `value.strip()` survives: all four new samples are pre-canonical | Gemini, OpenAI, Grok, GLM, Kimi | yes |
| 4 | Deleting `logger.warning(...)` survives — unpinned, and it is the ONLY trace | GLM, Kimi | yes |
| 5 | "IS re-offered" / "does carry a scalar" overclaims → eligibility / can carry | OpenAI, Grok | yes |
| 6 | "establishes IDENTITY" overreaches — our side is not in that comparison | OpenAI, DeepSeek, GLM, Kimi | yes |
| 7 | `_transcribe` says the anomaly is "recorded"; the dataclass says "Not persisted" | Grok | yes |
| 8 | README duplicates the migration docstring with RST backticks that render literally in .md | GLM | yes |
| 9 | Migration docstring narrates its own drafting history | GLM, Kimi | yes |

## A — persist `scalar_anomaly`? **5 of 7 say no; document it instead**

- **Mistral — CRITICAL, blocks.** "must be persisted to avoid overloading
  `venue_expiration_value IS NULL` with two distinct meanings."
- **OpenAI — HIGH, should block.** The warning "has separate retention, is not tied to
  `determination_id`, and cannot be queried alongside the row… it is transiently observed, not
  recorded in the append-only evidence ledger."
- **Grok — MEDIUM, not a block, and the strongest counter-argument.** Folding it into
  `fetch_error` would be *actively wrong*: `_UNCAPTURED_SETTLED` treats `fetch_error IS NULL` as a
  clean capture, so a numeric scalar would re-offer a contract that already holds a confirmed
  non-empty verdict — "the original bug, moved into the recapture loop." A second column is the
  honest long-term form but not this PR's job: nothing reads the distinction, live probes all send
  strings. "That sentence is the fix, not a column."
- **GLM — MEDIUM, acceptable IF documented durably**, and sharpened the question: a
  scalar-anomalous capture still satisfies `_UNCAPTURED_SETTLED` (fetch_error NULL, confirmed,
  non-empty result), so it **locks the contract out of re-offer permanently** — an unstated third
  exception to the rewritten row-vs-contract claim.
- **Kimi — MEDIUM, acceptable, and named the doctrine the author was standing on without saying
  it:** "`fetch_error` is persisted because `_UNCAPTURED_SETTLED` *consumes it in SQL*… Nothing in
  SQL consumes `scalar_anomaly`. The table stores what queries join on; the log stores what only a
  human diagnosing drift needs." Plus: the failure is self-amplifying (a WARNING on *every*
  capture), and the decision is reversible (`ALTER TABLE` does not fire the trigger).
- **DeepSeek — LOW**, not blocking; document it.
- **Gemini — acceptable scope line.** "adding a column to a strictly append-only evidence table for
  a field that nothing in the system reads yet… is an overreaction."

**Adjudication: no column. Document the ambiguity where a SQL reader lands (migration docstring +
the README's "may NOT claim" section), and pin the WARNING that is now the only trace.**

## B — `USABILITY_KEYS`: unanimous that the split is CORRECT and the formulation is a TRAP

Every leg agreed a garbage scalar must not kill verdict evidence. Every leg also flagged that
`(anomalies if key in USABILITY_KEYS else scalar_anomalies)` makes the non-usability side a silent
default. Proposed fixes: explicit `elif` + `raise` (Gemini); a per-field policy mapping (OpenAI,
DeepSeek); an import-time partition assert (GLM, Mistral); **derive `TRANSCRIBED_KEYS` from the two
named tuples** (Grok, Kimi) — chosen, because a new key then cannot be transcribed at all until its
side is declared.

Grok's nuance, which Kimi derived independently: the set is **not uniform**. A non-string `ticker`
already dies via `attachment`; a non-string `result` already dies via `bool(venue_result)`.
**`status` is the only usability key with no independent backstop** — misroute it and you get a
usable capture with an unreadable status, indistinguishable from absent-status. So `status` is
exactly the key where a misroute manufactures false evidence, and exactly the key the new test
covers. Kimi: that should be *a comment in the test*, or the next reader parametrizes over all
three, finds two "redundant", and learns nothing.

## C — surviving mutations

- `out[key] = value.strip()` (or `.casefold()`, NFC) — all four samples are fixed points. The test
  kills the *arithmetic* normalizer family (`.2f`, `repr(float(v))`, `:g`) but no *structural* one.
- `format(Decimal(value), "f")` — Grok; all four samples are Decimal fixed points, trailing zero
  included.
- delete `logger.warning(...)` — no `caplog` assertion anywhere. GLM: "visibility that no test pins
  is a claim, not a property."
- `USABILITY_KEYS = frozenset({"status"})` — the new test only sends `status=5`; dropping
  `ticker`/`result` still yields `is_usable False` via the backstops, so only channel attribution
  changes.
- Kimi on the sub-question: the formatting test *does* genuinely pin verbatim-ness against the
  parse-and-reformat class — `"75"` kills every fixed-decimal reformatter, `"77583.150"` kills
  trailing-zero strippers and every float round-trip. "What it does not pin is byte-fidelity
  against *editing* interpretations."

## D — prose

All five round-1 corrections verified TRUE by every leg that checked them (row-vs-contract against
the quoted `NOT EXISTS`; NUMERIC vs FLOAT; the 188 scoping; the restatement blind spot). Remaining:

- **GLM's blocker**: the class docstring's blanket "`None` means the key was absent" is now false
  for `venue_expiration_value`. "This is precisely 'a comment that outruns the code', in the PR
  that was opened to fix that."
- **Grok**: `_transcribe` calls the anomaly "visible, **recorded**, and off the usability path"
  while the dataclass says "Not persisted". "In a package whose job is the table, 'recorded' means
  070. That is a new overclaim traded for the old ones."
- **OpenAI/Grok**: "Such a contract **IS** re-offered" / "**does** carry a scalar" → eligibility and
  "can carry"; a recapture of a still-empty result still stores NULL.
- **OpenAI/DeepSeek/GLM/Kimi**: "establishes IDENTITY" overreaches — venue-internal consistency is
  the venue-side *half*; our settler is not in that comparison.

## E — worse than what it replaced

Nothing functional; every leg checked and found the behaviour strictly improved. Degradations named:
the "recorded" overclaim (Grok), the `else` branch as infrastructure for the B trap (Grok), the
RST-in-Markdown duplication (GLM), and the drafting-history narration in a migration file that will
be read for a decade (GLM, Kimi).

## Verdicts, verbatim

- **Gemini — MERGEABLE.** "The fix successfully quarantines a type error in an unread field from
  destroying a clean verdict, and the prose now accurately binds the subsystem's claims (Identity
  vs Validation) and database realities (Postgres NUMERIC)."
- **OpenAI — HOLD.** "the durable INSERT drops `scalar_anomaly`, then a clean verdict suppresses
  automatic recapture, leaving malformed-present and absent permanently indistinguishable under the
  current collector."
- **Grok — HOLD.** "the usability leak is closed and measured; `_transcribe` still says the
  type-error is 'recorded' while 070 persists an overloaded NULL, and the new tests pin `status`
  plus four decimal strings — not the split, not verbatim copy."
- **DeepSeek — HOLD.** "`USABILITY_KEYS` must be tied to `TRANSCRIBED_KEYS` at the point of key
  declaration, not as a parallel frozenset that silently defaults future keys to the non-usability
  side."
- **GLM — HOLD.** "the class docstring at this head still says '`None` means the key was absent from
  the response' — which this delta itself made false for `venue_expiration_value`, the exact
  comment-outruns-code defect this PR was opened to eliminate."
- **Kimi — MERGEABLE.** "the split is correct and test-pinned at the only point where a misroute
  could manufacture false evidence — `status` is the sole usability key whose type error isn't
  independently caught by `attachment` or `bool(venue_result)`, and it is exactly the key the new
  test destroys the capture over."
- **Mistral — HOLD.** "`scalar_anomaly` must be persisted to avoid overloading
  `venue_expiration_value IS NULL` with two distinct meanings."
