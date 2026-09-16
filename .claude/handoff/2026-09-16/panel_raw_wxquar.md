## External Code Reviews  —  **Focus:** Review this change as a whole. Please answer each of these directly and separately:

1. Name a mutation to this code that the accompanying test suite would NOT catch. Be concrete: give the exact edit, and say which test you expected to fail and why it does not. I have already hand-mutated eleven points and all eleven are now caught, so I am specifically looking for the ones I did not think of.

2. What could fail OPEN here — that is, silently do nothing, silently do less than it claims, or report a number that looks complete when it is not?

3. Are any of the factual claims in the prose (docstrings and comments) wrong, unsupported, or no longer true of the code beside them? Quote the sentence and say what the code actually does. Treat every stated number as a claim to check against the code, not as a given.

4. Is the choice of which rows to flag, and which to leave alone, defensible? If you would draw the line somewhere else, say exactly where and what evidence would settle it.

5. Anything about correctness, reversibility, or the operator's ability to understand what this did after the fact.

Where you assert a count, a test outcome, or a compile result, say so explicitly and say how you derived it, because I will run it.

---

### Gemini

Here is a review of the changes, answering your specific questions directly.

### 1. Name a mutation the test suite would NOT catch
**Mutation:** In `scripts/quarantine_weather_truncated_local_day.py` inside `classify()`, change `value = float(realized_value)` to `value = realized_value`.
**Expected failing test:** A type mismatch or sorting error in `TestSplitCityDays`.
**Why it does not fail:** Your test helper `_row()` uses a default `realized_value=80.0` (a Python `float`). The mock DB thus feeds `float` directly to `classify()`, making the `float()` cast an untested no-op. In production, a numeric/decimal column from Postgres (via `psycopg` or `asyncpg`) will yield a `Decimal`. Removing the cast will cause `unresolved_splits` to mix `Decimal` and `float` representations, or fail later when serializing the output, but the tests will remain green because they exclusively use floats. 

### 2. What could fail OPEN here?
**Missing/Unparseable Timezones fail OPEN.**
If a city is missing from `CITY_TIMEZONES`, or a contract fails to parse, `local_day_has_closed` and `locate` return `None`. The script catches this, increments an `unresolved` counter, and `continue`s—leaving the row **unflagged**.
In a quarantine context, failing to flag a contaminated row is failing OPEN (silently allowing bad data to remain in measurement). While the docstring defends this ("an unresolvable row is correlated with the defect... This pass flags only what it can prove"), it relies entirely on the operator reading the WARNING logs and manually intervening if the `unresolved` count is non-zero. 

### 3. Factual claims vs. code
**Claim:** *"Fail closed: A station we cannot place on a calendar gets NO window, rather than a UTC one"* (in `trainer.py` and `bias_trainer.py`).
**Fact:** This is true and supported by the code (`if anchor is None: unresolved_cities.append(city); continue`).
**Claim:** *"idempotent: _SCAN carries AND NOT COALESCE(quarantined, FALSE)... a second run of this one flags none of the rows it flagged before."*
**Fact:** True. Both `_SCAN` and `_FLAG` have this guard.
**Claim:** *"All 464 rows settled at a single instant... not one of them has a negative gap"* (Docstring). 
**Fact:** This is a prose description of production data state, but the script correctly relies on `settled_at` inherently providing this distinction via the structural `now=settled_at` predicate. 

### 4. Defensibility of the flagging boundary
**Highly defensible.** 
Choosing a structural predicate (was the window truncated?) over a value predicate (is the error > 3°F?) is exactly the right call for an immutable prediction ledger. A truncated window means the measurement apparatus was structurally compromised. Even if the recorded high matches the true high (e.g., the high occurred at 2 PM, and the window was cut at 8 PM), the provenance of that data is flawed. The ledger stores it as a complete daily summary, which is a lie. Flagging based on the gate timestamp cleanly isolates the mechanism of the error without requiring fuzzy tolerances or network oracles.

### 5. Correctness, Reversibility, and Operator Visibility
*   **Correctness (HIGH):** The closed-form math for `latest_closed_local_day` (`(now - margin).astimezone(...) - 1 day`) is mathematically beautiful. It entirely sidesteps DST walk-back bugs.
*   **Reversibility (HIGH):** The `--restore` mechanism is scoped perfectly. By strictly checking `quarantine_reason = %(reason)s`, it guarantees it won't trample the 171 rows flagged by the unmerged IEM script.
*   **Visibility (HIGH):** The `classify()` dry-run output is exceptionally thorough. Tallying "splits resolved" vs "splits unresolved" empowers the operator to see exactly how much ambiguity remains in the ledger before pressing the execute button. 

### Final Verdict
The code is remarkably robust, defensive, and well-reasoned. The structural separation of read-side logic vs write-side logic (using the shared identity test) is an excellent pattern. **Approve.**

---

### OpenAI

[ERROR] OpenAI (gpt-5.6-sol) codex exit 1: ed
ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 23rd, 2026 12:04 PM.
ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 23rd, 2026 12:04 PM.

---

### Grok

I did not run pytest, git, or Postgres. Counts below are arithmetic on the census you quoted or a direct reading of the files in the prompt.

## 1. Mutation the suite would not catch

**Primary (the complement of M4):** in `nws_fetcher.py`, `OBSERVATION_PUBLICATION_LAG_DAYS = 2` → `= 3` (or 4, 5, …).

I expected `TestReaderWindowsNeverMoveNewer.test_freshest_day_is_never_newer_than_the_old_utc_anchor` to fail, because that is the test the constant exists for. It does not: it only asserts `new_freshest <= old_freshest`. A *larger* lag makes the window *older*, so the inequality still holds. `test_the_freshest_day_has_always_closed` also still holds. Nothing in the shown 48+39 tests pins the value 2 against moving older. (M4, `2 → 1`, is the only direction that test can see.)

**Also uncaught — call sites the new tests never import:**

- `trainer.py`: `range(OBSERVATION_PUBLICATION_LAG_DAYS, n_days + OBSERVATION_PUBLICATION_LAG_DAYS)` → `range(0, n_days)` (or restore `datetime.now(UTC).date()`). `test_reader_windows_never_move_newer` re-derives the formula itself; it never loads `trainer.py` / `bias_trainer.py`.
- `strategy_wrapper.py`: `(anchor - timedelta(days=1))` → `(anchor - timedelta(days=0))` or `days=2`. No test in this change touches that file.
- `classify`: delete `if closed is None: … continue`. No test produces `unresolved["no_station_timezone"]`. Unknown cities die in `locate()` (`PHL`); mapped cities all resolve. `None` then becomes falsy, those rows get flagged, and every current test still passes.
- `classify`: delete `value = float(realized_value)` and `add(realized_value)`. Split tests pass Python `float`s. Live `NUMERIC` → `Decimal` would make `89.6` and `Decimal('89.6')` two values; false splits / false “unresolved” on real data, silent in unit tests.

## 2. What can fail OPEN

**Exit 0 on a partial write.** After `--execute`, `flagged != len(to_flag)` is a warning, then `return 0`. Same for restore `restored != n`. Automation will treat a torn apply as success.

**The printed TO FLAG is not ratcheted.** 2,989 lives only in the docstring. If `locate()` starts failing (parser change, new city), TO FLAG drops, unresolved warns, exit is still 0. A dry-run number that “looks like a complete pass” can be a subset.

**City-days that this pass empties are not reported.** Splits are only `len(all) > 1`. A city-day whose rows are all truncated and agree on one value is not a split: every row is flagged and **zero** ground-truth remains. Derived from your census: 2,989 flagged + 3,732 left standing + 171 already quarantined = 6,892, with 0 unresolved. The script reports 330 city-days / 8 splits on the scan and never says how many of those 330 go to zero survivors. Scoreboards then look complete over a quieter weather stream.

**Unresolvable rows stay in every scoreboard read.** `closed is None` / unparsed / naive `settled_at` → not flagged. That is fail-open on contamination. The prose even says a missing timezone is *correlated with the defect*. On 2026-09-16 the count is 0, so the open path is unexercised in prod and easy to miss later.

**`model_performance_series` is not rebuilt.** Forward reads of the ledger drop the rows; existing series points built from them remain. The execute path warns; dry-run only prints a count. Anyone who reads TO FLAG and not the series warning will think scoring is clean.

**Trainers:** unresolved cities are skipped and training continues. A model fitted on 14/15 cities still writes as a complete weather model. Fetch exceptions still `continue` (pre-existing).

**Second defect left standing by design:** the 3,365 + 464 post-close rows, including the pre-`abeba5a41` HIGH bias. Not a bug in *this* predicate, but it is a silent “CRPS looks fine” over a population #2125 already knows is dirty at the tail.

## 3. Prose that is wrong, unsupported, or will rot

**Wrong vs the test that supposedly pins it** (FILE 3):

> “At 2 days the freshest fetched day is one to two days OLDER than the old code’s, in every zone and at every hour — pinned by `test_reader_windows_never_move_newer`.”

The test allows equality. Counter-example from the same functions (not executed here; read off the closed form): 2026-09-12 20:00Z, NYC, `latest_closed` = 2026-09-11, new freshest = 09-09, old trainer freshest = `utc.date() - 3` = 09-09. Equal, not older. Eastern afternoon hits this often.

**Will become false the moment this file merges** (docstring + runtime warning):

> “`weather_settle:iem_delta_gt_3f` appears in NO committed file”

`PRIOR_REASON` *is* that string. After merge, `git log -S` will find this script. The runtime warning always prints that sentence and never checks git. The *useful* half (“no `--restore` path from any merged tool”) remains true; the “no committed file” half does not.

**Arithmetic in the docstring is consistent with the quoted census; one presentation is easy to misread.** 3,063 + 3,365 + 464 = 6,892 (I added it). 3,063 − 74 = 2,989 (I subtracted). Domain facts list 3,365 as True *and* 464 as True; the docstring says the third is “carved out of the second”. Total True is 3,829, not 3,365. Anyone adding “False + True” from the bullet list without the carve-out will think 464 rows are missing.

**Unsupported by code or by the census you gave** (treat as unverified, not as facts of this change):

- “341 city-days / 14 splits … 330 city-days / 8 splits”
- “14 of 14 … 8 of 8” resolve to a single surviving value
- “thirteen July/early-August splits ALL have the truncated rows reading HIGH — 13 of 13” and the LAX 89.6/91.4 story

Those numbers are not in the program. Tests *use* CHI 80.6/73.4 and LAX 89.6/91.4 as fixtures; that does not establish 13 of 13. The live report will print whatever `classify` computes; the docstring freezes a one-day measurement as if it were an invariant.

**“FAIL CLOSED ON A ROW IT CANNOT PLACE”** is the opposite of the scoreboard effect. The code leaves those rows in measurement. The body explains that; the heading does not.

**“the SAME function, with the same 60-minute margin”** — true: imported, default `LOCAL_DAY_CLOSE_MARGIN_MINUTES`. **“NO `--cutover`”**, **idempotent `_SCAN` guard**, **restore scoped to `REASON`**, **no series purge** — all match the code.

## 4. Where to draw the line

The structural cut (gate false at `settled_at`, 60-minute margin, skip already-quarantined) is defensible. Truncation is a provenance fact; coincidentally-correct values are unverifiable from the row, and a value oracle is the thing #2125 already applied and this pass is right not to redo. I would not switch to “flag only if a post-close sibling exists” (that would *keep* the worst city-days, the ones with no complete observation). I would not widen this pass over the HIGH-bias / rounding population; that would silently overturn #2125 on a predicate that cannot see that defect.

Where I would draw it differently:

- **Unresolvable timezone (fixable) vs unparseable ticker (permanent).** Missing `CITY_TIMEZONES` entry is exactly “days were never gated.” I would **refuse `--execute` (exit 1)** if `no_station_timezone` > 0, and still not flag unparseable ids. Evidence that settles it: the first new Kalshi city that lands in the ledger before the map is updated — if any such row exists, this pass’s own warning is already arguing against leaving it in.
- **Report emptied city-days as a first-class number** (and maybe a named list). Same predicate; different operator picture. Evidence: `GROUP BY city, target_date` on `_SCAN` rows, count groups with zero `closed is True` after classify. If that count is 0, the current report is enough; if not, it is a hole.
- **Do not restamp the 171.** Agree. Different provenance, no restore tool; mixing reasons is worse than leaving them.

The 60-minute margin flags the hour after local midnight, which may already have the :53 METAR. That is conservative in the irreversible-write direction and matches the shipped gate. Keep it; do not invent a second margin here.

## 5. Correctness, reversibility, after-the-fact

**Correctness of the oracle pairing.** `latest_closed_local_day` is the closed form of `local_day_has_closed` (subtract margin on the instant, then convert; `date(y,m,d)` to dodge the `.date()` ratchet). The identity tests are the right anti-drift device — for the helper. They do not prove the trainers or the wrapper call it. That is the correctness gap that matters in production: the defect being fixed is unnamed UTC `.date()` at the *readers*, and those three call sites are untested in this change.

**Wrapper vs trainers disagree on “how far back.”** Trainers start at `anchor - 2`; the wrapper keeps `d >= (anchor - 1).isoformat()`. Documented as err-toward-keeping. String compare is safe only if `d` is ISO `YYYY-MM-DD`. Early eviction is the harmful direction; this errs the right way, but the `days=1` is a magic number with no test.

**Reversibility.** `--restore` matches `quarantine_reason = REASON` only, no domain filter (intentionally; uniqueness is tested against other `scripts/quarantine_*.py`). Dry-run default; restore returns before `_SCAN`. Good. Caveats: restore + execute is the apply path (`--restore` is not a dry-run flag); mismatch still exits 0; the 171 IEM rows cannot be restored by any merged tool, including this one. No quarantine timestamp; after the fact the operator has the reason string on the row and the log of counts, **not** the id list. Recovery query is `WHERE quarantine_reason = '<REASON>'`.

**Operator picture after apply.** Per-model TRUNCATED tallies are good. Missing: expected 2,989 vs actual, emptied city-days, prediction ids, non-zero exit on mismatch/unresolved. Series-point warning is the right instruction (`rescore_scoreboard.py`) and easy to skip. Ledger remains append-only; this does not rewrite `realized_value`. That is the right house mechanism.

---

### Severity summary

- **HIGH** — Reader call sites (`trainer.py`, `bias_trainer.py`, `strategy_wrapper.py`) untested; LAG `2→3+` and call-site regressions would ship green. This is the actual product change for #2106 on the read path.
- **HIGH** — `main()` always returns 0, including scan/write mismatch; TO FLAG is not checked against 2,989.
- **MEDIUM** — Unresolvable rows fail open into scoreboards; `no_station_timezone` untested; emptied city-days unreported; series points not rebuilt.
- **MEDIUM** — Docstring claims that are false (always-older windows), will rot on merge (git -S), or are census frozen as if code-backed (341/330, 14/14, 13/13).
- **LOW** — `float()` on `realized_value`; restore warning text; “FAIL CLOSED” heading; `WeatherContractParser()` per row.

The quarantine predicate itself — import the shipped gate, tri-state `None`, scan/update guards, reason distinct from `PRIOR_REASON`, restore scoped, no domain-wide series purge — is the right shape and matches the two sibling scripts. I would ship the helper + script logic after pinning LAG against getting *larger*, testing the three call sites, exiting non-zero on mismatch/unresolved-timezone, and printing emptied city-days. I would not treat the docstring census as a test.

---

### DeepSeek

[ERROR] DeepSeek (deepseek-v4-pro) HTTP 402: Insufficient Balance

---

### GLM

## Overall verdict

The shipped logic looks correct. I found no bug in `classify()`, `latest_closed_local_day`, or the SQL that would mis-flag a row on the real corpus. The serious problems are (a) **test coverage that is claimed but not present** — six of the 39 "passing" tests have no bodies, and none of Files 4–6 is tested at all — and (b) a handful of prose claims that are wrong or no longer true. Nothing CRITICAL; several HIGH.

---

## 1. Mutations the suite would NOT catch

**(a) `classify()`: `if len(v["all"]) > 1:` → `if len(v["all"]) >= 1:`** — the best one, because the test that exists to catch it is empty.

- Expected to fail: `test_one_value_across_many_strikes_is_not_a_split`. It does not fail because its body is literally `...`.
- Why nothing else catches it: I walked every assertion on `splits` / `splits_resolved` / `splits_unresolved`. Every test that asserts on splits constructs city-days with **two distinct values** (`TestSplitCityDays` throughout, the partition test). The tests that *do* create single-value city-days (`test_the_same_row_settled_after_local_close_is_left_alone`, `test_models_are_kept_apart` — all rows default `realized_value=80.0` — the boundary params, the main-driven tests) assert only on `to_flag`/`checked`/`quarantined`, never on `splits`. So the mutated threshold changes no asserted output anywhere.
- Production effect: "carrying MORE THAN ONE realized_value" prints **every** checked city-day (330 on gmk instead of 8), and `splits_resolved` becomes "city-days with exactly one post-close value" — a plausible-looking, wrong census that an operator reconciling against #2125 would trust.

**(b) `strategy_wrapper.py`: `timedelta(days=1)` → `timedelta(days=0)`** in `if anchor is None or d >= (anchor - timedelta(days=1)).isoformat():`.

- Expected to fail: nothing — no test in the presented suite (Files 7 and 8) imports `strategy_wrapper`, `trainer`, or `bias_trainer`. File 7 tests the *primitives* (`latest_closed_local_day`, the lag constant); the three call sites are untested. Your eleven mutations were all in the primitives or the script, which is exactly why they were all caught.
- Production effect: for every US zone, `anchor` = UTC-date − 1 for roughly 19 of every 24 hours, so the cutoff becomes D−1 — **one day newer than the old `today_utc − 2` cutoff** — reintroducing the early-eviction cold-start defect this hunk exists to fix, in the *real* production domain.

**(c) `trainer.py`: `range(LAG, n_days + LAG)` → `range(LAG, n_days + LAG - 1)`** (same in `bias_trainer.py`). Silently trains on one fewer day per city per run. Same reason it survives: the range construction is never tested.

**(d) `REASON = "..."` → any other distinct string.** `test_the_reason_stamp` checks only *distinctness* (from `PRIOR_REASON` and siblings), never the value. Contrast: `PRIOR_REASON` is pinned by an exact-value assert. Effect: rows flagged by a previous build become unreachable by `--restore`, because the match key changed — the exact mechanism by which the 171 IEM rows were orphaned. This is a live reversibility hazard, not just a test gap.

**(e) Log-only class:** any text mutation inside the four `_COUNT_*` queries (e.g. dropping `AND domain = %(domain)s` from `_COUNT_SERIES_POINTS`). If the in-memory stand-in dispatches on identity with `script._COUNT_*` by reference — the comment says it dispatches on "EXACT SQL string identity against … the four COUNT queries," which reads as reference identity — the mutated SQL is still recognized and the canned count returned. Worth checking which it is; if the stand-in hardcodes SQL text, this one is caught by its `AssertionError`.

Side note on M4, since you'll re-run it: lag 2→1 is caught **only by the `old_offset=3` parametrization**. With `anchor = D−1`, lag 1 gives `D−2 > D−3`. The `old_offset=2` branch never fails (new `D−2 <= D−2`). Derivation: `anchor = local_date(now − 60 min) − 1 ∈ {D−1, D−2}` for all six zones. Know which half of that parametrize is carrying the test.

---

## 2. What fails OPEN

- **Six vacuous tests inflate "39 tests, all pass."** Derived by counting collected items: TestTheTruncationPredicate 12 (boundary contributes 8) + TestFailsClosed 4 + TestPerModelTallies 1 + TestSplitCityDays 7 + TestTheReasonStamp 5 + TestMainIsDriven 10 = 39 — and the count *includes* `test_one_value_across_many_strikes_is_not_a_split`, `test_different_cities_on_one_day_are_different_city_days`, `test_restore_dry_run_writes_nothing`, `test_unsettlement_and_valueless_rows_never_reach_classify`→`test_unsettled_and_valueless_rows_never_reach_classify`, `test_another_domains_rows_are_untouched`, `test_an_empty_population_returns_early_without_flagging`, all of which are `...` stubs. `test_it_is_distinct_from_every_other_merged_quarantine_pass` is presented as docstring-only; if that's the actual file content, it is vacuous *while its own docstring claims it isn't*. **HIGH.** The specific things the suite claims to guard — split semantics, restore dry-run, cross-domain safety — are precisely the unguarded ones.
- **Exit code 0 on a partial apply.** `flagged != len(to_flag)` (scan/apply TOCTOU) logs a MISMATCH warning and `return 0`. Same for the restore count/write mismatch. An operator scripting on exit status sees success on an incomplete remediation that "looks complete." Return 1 on both. **MEDIUM.**
- **The reader-side changes can silently no-op.** `city_timezone` catches `ZoneInfoNotFoundError` and returns `None` (fail-closed per its docstring), which on the reader side means *exclude the city*. A host tzdata regression makes **every** city unresolved → `dates_by_city` empty → the training loop body never runs → training "succeeds" on zero observations, with per-fetch failures logged only at DEBUG. Nothing shown fails when the corpus comes back empty. Hard-fail if `dates_by_city` is empty or `observations` is empty. **MEDIUM** — and this is the production domain.
- **The series-point survival warning only prints after `--execute`.** The dry-run the operator approves on shows the count at INFO but not the "points already built from flagged rows survive" warning. Move the warning above the execute gate. **LOW.**

---

## 3. Prose claims that are wrong, unsupported, or no longer true

1. **File 3:** *"At 2 days the freshest fetched day is one to two days OLDER than the old code's, in every zone and at every hour — pinned by `test_reader_windows_never_move_newer`."* **Wrong for `trainer.train_from_api`.** Old trainer freshest = `today_utc − 3`; new = `anchor − 2 ∈ {D−3, D−4}`; when `anchor = D−1` — most of the UTC day, every zone — it is **zero** days older, i.e. equal. "One to two" holds only for `bias_trainer` (old = D−2). And the test pins only `<=` (never newer), not "older by at least one" — as my M4 analysis above shows, the test cannot pin that, because equality is legal. **MEDIUM** — this is the stated safety property.
2. **Script docstring and the runtime warning:** *"`weather_settle:iem_delta_gt_3f` appears in NO committed file"* / *"That string appears in no committed file in this repository."* **No longer true of the code beside it** once this merges: `PRIOR_REASON = "weather_settle:iem_delta_gt_3f"` sits in this file, pinned by an exact-value assert. An operator who `git grep`s will find it and distrust the warning. Reword to "no committed code *writes* it."
3. **Script docstring:** *"Widening this pass to cover it would overturn that decision silently, on a predicate that cannot see the defect it is named for."* The 2026-08-02 fetcher defect has a fully **structural** predicate available — `target_date` before the `abeba5a41` fix — so "cannot see" is false. The real and sufficient reason is deference to #2125's operator decision. Say that; the current phrasing claims an impossibility.
4. **`quarantine_mlb_lookahead_rows.py`** is cited in the NO-PURGE paragraph but is not among the two merged siblings in the context I was given (`mlb_wrong_day_settlements`, `festina_decision_prices`). If it doesn't exist, the comparison is unsupported. Verify.
5. **File 8's header "39 tests, all pass"** — the count is arithmetically right (derivation in §2) but ~6 of them assert nothing, so it overstates coverage. File 7's "48" checks out (6+6+6+5 margin-params +3+4 +12+6 = 48).
6. **Bucket table:** *"the three buckets are disjoint and sum to 6,892; the third is carved out of the second"* — consistent only if "carved out" means the 3,365 *already excludes* the 464 (total closed = 3,829). The row label "local day HAD closed at settle 3,365" then under-describes that bucket. Minor wording.

Claims I checked and found **correct**: 2,989 = 3,063 − 74; 97 = 171 − 74; 14 − 6 = 8; the DST dates (2026-03-08, 2026-11-01); the closed-form derivation in `latest_closed_local_day` (I verified the identity `midnight(d+1) <= x ⟺ d+1 <= local_date(x)` holds even when `date(m) == date(x)`); the per-station boundary instants in the parametrized tests (recomputed EDT/CDT/MDT/PDT closes: 05:00Z/06:00Z/07:00Z/08:00Z on 2026-09-09 — all eight cases correct); "roughly half" (3,160/6,892 flagged ≈ 46%).

---

## 4. Is the line defensible?

**The truncation seam: yes, strongly.** Using the settler's own gate, imported, evaluated at `settled_at`, including the 60-minute margin, is the right line — it's consistent by construction with what the fixed settler would have refused to write, and per-row structural judgment removes the deploy-instant problem that `festina` genuinely has. The 74 overlapping rows: right call — already excluded from reads, and re-stamping would hijack both provenance and restore scope.

**Two places I'd press:**

- **The pre-2026-08-02 fetcher cohort left in measurement.** Deferring to #2125 is defensible; the docstring's *justification* is not (see §3.3). Where I'd actually draw the line: I'd probably also defer, but on the honest ground (operator decision, thin CRPS stream), and I'd cite where #2125's CRPS-impact analysis lives. If that analysis isn't in the repo, the deference is to a decision not in evidence, and a structural `target_date < 2026-08-02` predicate is sitting right there.
- **Rows settled between local midnight and midnight+60 min.** These are flagged although the day *had* ended — only the publication margin was unmet. I agree with flagging them (the settler's gate is the oracle; the final METAR hadn't published), but this is the one place a critic draws the line differently, and the size of that cohort is **neither measured nor reported**. It's cheap to add: count rows where `midnight(target+1) <= settled_at < midnight(target+1) + 60min`. That number is the entire cost of the margin's inclusion in this pass.

---

## 5. Correctness, reversibility, after-the-fact

- **Reversibility design is good**: flag + reason, no deletes, restore scoped by reason, dry-run default, restore never reaches the scan. The strongest after-the-fact property is that the flagged set is a *pure function of the ledger* — re-running the dry-run reconstructs it. But that holds only while `REASON` and the predicate are unchanged, and `REASON`'s value is unpinned (mutation 1d) — a reword between apply and restore orphans rows exactly the way the 171 were orphaned. Pin it with an exact-value assert like `PRIOR_REASON` already has. **MEDIUM.**
- **Partial-apply exit 0** (§2) is the main after-the-fact hazard: a partial flag with a success exit code makes the re-derivable set ambiguous.
- **The 171**: correctly surfaced, correctly not repaired. Note the prose tension: OPERATIONAL says "their reason string stays pointed at the pass that can restore them," and later concedes nothing can restore them. The second statement is the true one; cut the first.
- **The ratchet evasion** — `date(local.year, local.month, local.day)` to dodge `check_civil_day_basis`'s `.date()` token match — is candidly documented and defensible under ADR-029 R3 (the basis *is* named: `tz`). But it commits a reusable exemplar of "how to write a civil-day derivation the gate cannot see," and the gate's baseline cannot be amended. The mitigations are the comment and the identity test; the risk is the next author copies the shape without the naming. File the gate gap (token matching can't recognize component extraction after `astimezone`) rather than only working around it. **MEDIUM.**
- Minor: `str(prediction_id)` is correct for real `uuid.UUID` returns, but every test passes `str` ids, so that cast is never exercised against its actual input type.

**Fix list, in order:** fill in or delete the six stub tests (and confirm the sibling-REASON test has a body); add tests for the three call sites in Files 4–6 (at minimum: eviction cutoff never newer than old, trainer window length, empty-`dates_by_city` behavior); pin `REASON` by value; return 1 on both count/write mismatches; hard-fail empty training corpora; correct the four prose items in §3; report the within-margin cohort count.

---

### Kimi

# Verdict

The core design — oracle-by-import, tri-state kept distinct, dry-run default, guard repeated in scan and flag, scoped restore, no value rewrites, honest cost accounting — is sound, and the arithmetic in the docstring checks out against every census figure you provided (3,063+3,365+464=6,892; 74+97=171; 3,063−74=2,989; 14−6=8; the five earliness figures match). I also verified both test-count claims by enumeration: File 7 = 6+6+6+5+3+4+12+6 = **48** ✓; File 8 = 12+4+1+7+5+10 = **39** ✓ (the 8-row parametrize counted as 8, each `...` stub counted as one). The problems are at the edges: what the test harness cannot see, what the prose overclaims, and one reporting gap that matters at this scale.

---

## 1. Mutations the suite would NOT catch

Your eleven mutants cluster around `classify`, `latest_closed_local_day`'s arithmetic, and the two guard substrings. The blind spots are everything outside that: the SQL text the fake self-adapts to, the three modified production files, the safe direction of the new constant, the DST×margin cross-product, and the non-pytest gate.

**M-A (HIGH, my headline): mutate `SET quarantined = TRUE` → `SET quarantined = FALSE` in `_FLAG`.**
- Expected to fail: `test_execute_flags_exactly_the_truncated_rows` (it asserts `rows[0]["quarantined"] is True`).
- Why it doesn't: per File 8's own module docstring, the stand-in "dispatches on EXACT SQL string identity against `script._SCAN` / `script._FLAG` / ..." and "applies the quarantined guard ... and sets rowcount". It matches the incoming SQL against the *mutated* `script._FLAG` (identity is preserved — same object), and its SET behavior is hardcoded, not parsed from the SQL. So the fake sets `quarantined=True` no matter what the constant says. The only literal substrings asserted anywhere about `_FLAG` are `NOT COALESCE(quarantined, FALSE)` (that's how M11 was caught) — nothing pins the SET clause, the target column, or the `::uuid[]` cast.
- Production effect of this exact mutant: `rowcount == len(to_flag)`, so **no mismatch warning**, log reads "flagged 2,989 row(s) quarantined (expected 2,989)", exit 0 — and zero rows are actually quarantined. Only re-running the dry-run (TO FLAG still 2,989) would reveal it. Same family, same invisibility: `prediction_id = ANY(...)` → `contract_id = ANY(...)`; dropping `::uuid[]` (real PG raises `uuid = text`, suite green); dropping `quarantine_reason = %(reason)s` (rows flagged with NULL reason → `--restore` finds nothing → no tool path back).
- Derivation caveat: I'm inferring the fake's hardcoded SET behavior from File 8's docstring, since the fake's body is elided. If it actually parses the SQL, this is caught — but then M10/M11 would have been caught by the fake too, and you added string assertions instead, which suggests it doesn't parse.
- Fix: a golden-string assert on the full text of `_FLAG`/`_SCAN`/`_RESTORE` (cheap, catches every text edit), and a post-write closed-loop check in `main`: after execute, run a `SELECT count(*) ... WHERE quarantined AND quarantine_reason = %(reason)s` (you already have the query shape in `_COUNT_RESTORABLE`) and require it to equal the expected cumulative count. That turns the silent-no-op into a hard failure.

**M-B (MEDIUM): wall-clock reorder in `latest_closed_local_day`.**
- Exact edit: `local = (now - timedelta(minutes=margin_minutes)).astimezone(tz)` → `local = now.astimezone(tz) - timedelta(minutes=margin_minutes)`.
- Expected to fail: `TestAgreesWithLocalDayHasClosed` (the DST variants) or `test_identity_holds_for_any_margin_including_one_over_a_day`.
- Why it doesn't: (i) the margin sweep runs only over `2026-09-12` + 30 h — no DST transition in its window; (ii) the DST identity tests run only at the default margin (60 min), and at margin 60 the one-hour wall/elapsed discrepancy — which exists only for `now` within ~60 min after the transition instant — never crosses a local midnight, so the returned *date* is identical. I hand-simulated both expressions in the fall differ-window (`now ∈ [06:00, 07:00)Z` on 2026-11-01): wall-subtraction lands 00:xx Nov 1, elapsed lands 01:xx Nov 1 — same date, tests green. A combination that *would* expose it: margin=180, `now=2026-03-08T07:30Z` — shipped anchor = Mar 6, mutated anchor = Mar 7, identity breaks. No tested (margin, instant) pair has the discrepancy straddling midnight. This is precisely the construction the function's own docstring forbids ("converting first and subtracting from a wall clock re-introduces exactly the bug") — and the suite does not enforce the docstring.
- Honest caveat: at the shipped margin of 60 this mutation is **benign at date granularity** — the discrepancy is real but never flips the returned date. So this is a test-gap finding, not a live bug. Fix anyway: run the margin parametrization across the two transition windows (add e.g. margin=120 and 180 over `2026-03-08T06:00Z`+6h), or delete the overclaim from the docstring (see Q3-c).

**M-C (MEDIUM): `OBSERVATION_PUBLICATION_LAG_DAYS` 2 → 3.**
- Expected to fail: `test_freshest_day_is_never_newer_than_the_old_utc_anchor`.
- Why it doesn't: that property is one-sided (`new_freshest <= old_freshest`), and `anchor−3 ≤ anchor−2` trivially preserves it; `test_the_freshest_day_has_always_closed` also still passes. Both File 7 consumers of the constant use it *symbolically* — nothing in the shown suite asserts the literal `2`. Your M4 (2→1) was caught because reduction violates the floor; the suite is blind in the increase direction. Silent effect: every training window shifts one day staler, and File 3's prose range becomes wrong in the other direction.
- Derivation caveat: inferred from the two shown test files; if another (unshown) test pins the literal, this is caught.
- Fix: one line — `assert OBSERVATION_PUBLICATION_LAG_DAYS == 2  # pinned: change deliberately, see nws_fetcher docstring`.

**M-D (HIGH, a coverage hole, three instances): the modified regions of `trainer.py`, `bias_trainer.py`, and `strategy_wrapper.py` have no tests in the accompanying suite.**
- Exact edits: (i) `strategy_wrapper.py`: delete `anchor is None or ` — unresolvable-city entries are now evicted, the exact thing the comment says the branch exists to prevent; (ii) `trainer.py`: replace the `anchor is None → continue` with a `datetime.now(UTC).date()` fallback — reintroduces the #2106-class defect in the fail-closed branch; (iii) `trainer.py`: `range(LAG, n_days + LAG)` → `range(LAG, n_days)` — trains on two fewer days per city, and since `total` is derived from `dates_by_city`, even the progress fraction stays consistent — fully silent.
- Expected to fail: some test importing these modules. None exists in Files 7–8 — derived from the shown imports (`station_tz`, `nws_fetcher`, the script) and class names. If pre-existing tests cover these files elsewhere, verify they exercise the *new* branches; a revert-to-UTC-anchor mutant passes everything shown.

**M-E (LOW, conditional): `date(local.year, local.month, local.day)` → `local.date()`.** Semantically identical; all 48 pass. Only `check_civil_day_basis.py` catches it — outside pytest. If CI runs that gate, caught there; if not, silent. Also: `LOCAL_DAY_CLOSE_MARGIN_MINUTES` 60→45 survives Files 7–8 as shown (File 8's instants only bound the margin to (30 min, 61 min]; File 7 is margin-agnostic since both sides share the constant) — caught only if PR #2134's own `station_tz` tests, not provided to me, pin the literal.

---

## 2. What fails OPEN

1. **HIGH — The execute path never verifies the write happened, and every anomaly exits 0.** Flag-mismatch and restore-mismatch are `logger.warning` *after the transaction commits*; `main` returns 0 regardless. Combined with M-A, the apply can do literally nothing while printing a success line. Fixes: (a) do the count check inside `db.transaction()` and raise to roll back — note `rowcount` can only be `< expected` (the guard is monotonic), so abort is strictly safer than warn; (b) non-zero exit on mismatch; (c) the closed-loop recount from Q1/M-A.
2. **MEDIUM — Fully-flagged city-days are invisible.** The census names only *split* city-days that fail to resolve. A city-day whose every row settled early with one agreed value is not a split, is not named, and after execute has **zero rows in measurement** — its entire ground truth leaves the scoreboard. Given pre-fix city-days may have no post-close rows, this could be most of the 330. "city-days seen: 330; splits: 8; resolved: 8" *looks* complete; the missing number is "city-days with no surviving unquarantined row: N". This is the same "CRPS stream already thin" concern the docstring quotes against widening — except this pass removes ground truth at ~15× the 171-row scale without printing the number. Fix: track `bucket["survivors"]` empty-after-flagging and report the count (list if small) before the execute prompt.
3. **MEDIUM — `checked == 0` with `scanned > 0` is warn-only.** If `WeatherContractParser.extra` ever renames `city`/`target_date`, every row becomes `unparsed_or_unknown_city`, TO FLAG = 0, exit 0 — indistinguishable from "already remediated" without reading the warning. The measured unresolved count is 0 of 6,892, so a hard gate costs nothing today: in `--execute`, refuse on any unresolved row unless `--allow-unresolved` is passed. The docstring's "refusing would block a remediation forever" argument is answered by the explicit override.
4. **LOW — `strategy_wrapper`: unresolvable city ⇒ entry kept forever** and re-fed to `feeder.feed` every cycle (old code evicted everything after 2 days). A bogus normalized city becomes a permanent resident and a perpetual feed attempt. Keep-but-cap (evict after N days regardless) or count-and-warn.
5. **LOW — no reconciliation to the census.** On gmk today, `scanned` should print 6,721 (= 6,892 − 171) and LEFT should print 3,732 (= 3,268 + 464). Print both derivations so the operator can tie the run to the documented census at a glance; if `scanned` ever prints 6,892, the guard is broken and the number says so.
6. **LOW — NaN `realized_value`** passes `IS NOT NULL`, and since NaN ≠ NaN a single city-day can phantom-split and `sorted()` over NaNs is garbage. If the column is `numeric` PG allows NaN. One `= value` self-check or `IS NOT DISTINCT FROM` in the census would do.

---

## 3. Prose claims that are wrong, unsupported, or stale

1. **MEDIUM — File 3:** *"At 2 days the freshest day either trainer fetches is one to two days OLDER than the old code's, in every zone and at every hour — pinned by `test_reader_windows_never_move_newer`."* False for `train_from_api`. Old freshest = `utcdate − 3`; new = `anchor − 2 ∈ {utcdate−3, utcdate−4}`, so the shift is **0–1 days, and at most hours it is 0 — equal, not older**. I evaluated both windows at NYC, `2026-09-12T12:00Z`: old freshest = Sep 9, new freshest = Sep 9. Only `bias_trainer` (old offset 2) sees 1–2. Additionally the cited test pins only `<=`, not the magnitude — so the sentence is wrong *and* its cited pin doesn't pin it. Fix the sentence ("never newer; 0–1 days older for `train_from_api`, 1–2 for `bias_trainer`") or assert both bounds.
2. **LOW — `trainer.py` and `strategy_wrapper.py` comments:** *"for up to seven hours out of every twenty-four"* / *"up to seven hours a day the UTC date is one ahead of a Pacific station's."* True only during PDT. In standard time Pacific is UTC−8, so it's **eight** hours (00:00–08:00Z). File 3's "4h Eastern to 7h Pacific" is fine because it explicitly cites the *measured* (September) figures; these two sentences state a year-round bound. Say "up to eight".
3. **LOW–MEDIUM — File 2 docstring:** *"Doing it the other way — converting first and subtracting from a wall clock — re-introduces exactly the bug this module exists to remove."* Overstated *for this function's return type*: at margin 60 the wall/elapsed discrepancy never crosses a local midnight (derivation in Q1/M-B), so the returned date is unaffected; the hazard is real only for margins whose residue mod 24h straddles midnight across a transition — which the tests never exercise. Either add the crossing test or soften the sentence; right now the prose forbids something the suite can't see and the shipped margin can't trigger.
4. **LOW — quarantine docstring:** *"the SAME function, with the same 60-minute margin, that #2134 put in front of the settler … cannot drift into disagreeing."* True only while neither side overrides `margin_minutes`. If ops ever runs the settler at margin 90 and this pass re-runs at the default, rows legitimately settled in [+60, +90) get flagged. The script imports the function (good) but nothing pins the two margins to each other. Say "cannot drift as long as neither side overrides the margin", or read the settler's configured margin.
5. **Verify before merge (could be HIGH) — the NOTE's mechanism claim:** *"`check_civil_day_basis.py` matches the `.date()` TOKEN."* If that matcher reads comments/docstrings, this change **adds ~7 literal `.date()` occurrences in prose** — I count: the NOTE itself (2: "`local.date()`", "the `.date()` TOKEN"), `latest_closed_local_day` docstring (1), trainer comment (1), nws_fetcher comment (1), strategy_wrapper comment (1), quarantine docstring (1) — into a gate whose baseline *cannot be amended*: the change self-blocks. If the gate is AST call-site only, the prose is inert and "TOKEN" is loose wording. I can't tell from here; you can, in one command.
6. **LOW–MEDIUM — dangling citation:** the docstring twice cites `scripts/quarantine_mlb_lookahead_rows.py` ("Unlike the MLB lookahead pass", the purge paragraph). The change context names the merged MLB sibling as `quarantine_mlb_wrong_day_settlements.py`. I cannot confirm a file named `quarantine_mlb_lookahead_rows.py` exists; the sibling-collision test globs `quarantine_*.py` so it won't notice a wrong name in prose. Verify; if it doesn't exist, two citations point at nothing.
7. **LOW — sign convention unstated:** *"the ledger reads HIGH — median −0.8F with a 15% tail over 3F, against +0.6F and a 2% tail afterwards."* Consistent only if the delta is IEM−ledger; under ledger−IEM it contradicts itself. One clause fixes it.
8. **LOW — citation typo:** File 3 pins `test_reader_windows_never_move_newer`; no test by that name exists (the class is `TestReaderWindowsNeverMoveNewer`; the test is `test_freshest_day_is_never_newer_than_the_old_utc_anchor`).
9. **Unverifiable-from-here (keep the reproduction commands in the repo):** "341 city-days / 330 city-days"; "14 of 14 and 8 of 8 decisive"; "re-deriving … reproduced all five to three decimals". Everything I *could* check against the provided census — the bucket sums, 74/97/171, 2,989, 14−6=8, the earliness figures, 48 and 39 test counts — checks out.

---

## 4. Is the flag line defensible?

**Yes, with one line I'd move and two numbers I'd demand before execute.**

- **The predicate itself (flag iff `local_day_has_closed(city, target, now=settled_at) is False`): defensible.** The provenance argument is correct — a truncated-day high is a lower bound stored as a measurement, indistinguishable from a complete one from the stored row — and using the gate's own imported function is the right anti-drift mechanism (modulo the margin caveat, Q3-4). The margin-window over-flag (rows settled between local midnight and +60 min, whose civil day *had* ended) is the one place you could carve: those rows missed only the publication tail. I would **not** carve it — carving means the oracle is no longer the gate's own definition of "closed" — but I would *count* it: print how many of the 2,989 settled within [midnight, +60min). Evidence that settles whether anyone should care: the gap-to-close histogram over the 2,989, which you can produce today from the census.
- **Where I'd draw the line differently: unresolved rows.** Warn-only in execute mode is the wrong default *because* the measured count is 0 of 6,892 — a strict gate costs nothing and converts a correlated-with-the-defect silent risk into an explicit operator decision. Refuse execute on unresolved > 0 unless `--allow-unresolved`. (The docstring's "would block a remediation forever" is answered by the override flag.)
- **Fully-removed city-days: keep flagging them** (the provenance argument doesn't depend on a contradiction existing), **but quantify the removal** (

[WARN] Kimi (kimi-k3) stream interrupted: TimeoutError

---

### Mistral

### **1. Mutation the Test Suite Would NOT Catch**
**Problem:**
The test suite does **not** verify that `latest_closed_local_day` correctly handles **DST transitions** when the margin spans the transition. Specifically, if `margin_minutes` is set to a value that crosses a DST boundary (e.g., 120 minutes during the "fall back" transition), the current tests do not check whether the subtraction of `margin_minutes` from `now` correctly accounts for the repeated hour.

**Mutation:**
In `station_tz.py`, change:
```python
local = (now - timedelta(minutes=margin_minutes)).astimezone(tz)
```
to:
```python
local = (now - timedelta(minutes=margin_minutes + 60)).astimezone(tz)  # Incorrectly adds an extra hour
```
**Why it matters:**
This would cause `latest_closed_local_day` to return a day **one day earlier** than it should during DST transitions, but the existing tests only check **hour-by-hour** and **day-by-day** consistency, not **margin-specific DST edge cases**. The `test_identity_holds_across_the_autumn_dst_transition` test would still pass because it only checks the **identity** between `local_day_has_closed` and `latest_closed_local_day`, but both functions would be **equally wrong** in this case.

**Expected test to fail (but does not):**
`test_reader_windows_never_move_newer` (in `test_latest_closed_local_day.py`) would **not** catch this because it only checks that the freshest day does not move **newer**, not that it is **correct**. The mutation would make the window **older**, which the test does not guard against.

**Fix:**
Add a test that explicitly checks `latest_closed_local_day` during DST transitions with a margin that spans the transition. Example:
```python
def test_margin_spanning_dst_fall_back(self):
    # DST ends at 2:00 AM on 2026-11-01 (clocks go back to 1:00 AM)
    now = datetime(2026, 11, 1, 6, 0, tzinfo=UTC)  # 1:00 AM EST (after fall back)
    anchor = latest_closed_local_day("NYC", now=now, margin_minutes=120)
    assert anchor == date(2026, 10, 31)  # Should be 10-31, not 10-30
```
**Severity:** **HIGH** (DST transitions are a known source of bugs, and this could silently corrupt training windows.)

---

---

### **2. What Could Fail OPEN (Silent Failure Modes)**
#### **(A) `latest_closed_local_day` with a **naive `now`** in `strategy_wrapper.py`**
**Problem:**
In `strategy_wrapper.py`, `on_cycle_start` calls:
```python
now = datetime.now(UTC)
anchor = latest_closed_local_day(norm, now=now)
```
If `datetime.now(UTC)` somehow returns a **naive** datetime (e.g., due to a misconfiguration or a bug in `UTC`), `latest_closed_local_day` will **raise `ValueError`**, but the exception is **swallowed** by the `try/except` block in the feeder:
```python
try:
    await self._feeder.feed(self._children(), cities, contracts)
except Exception:
    logger.exception("weather feeder.feed failed")
```
This would **silently drop all weather contracts** for that cycle, with no indication that the root cause was a **naive timestamp**.

**Why it matters:**
The operator would see a generic `feeder.feed failed` log, but the **real issue** (naive `now`) would be hidden. This is a **fail-open** because the system continues running, but weather contracts are **not refreshed**.

**Fix:**
Explicitly validate `now` before calling `latest_closed_local_day`:
```python
now = datetime.now(UTC)
if now.tzinfo is None:
    logger.error("datetime.now(UTC) returned a naive timestamp — weather contracts will not be refreshed")
    return
```
**Severity:** **CRITICAL** (Silent data loss in production.)

#### **(B) `OBSERVATION_PUBLICATION_LAG_DAYS` Too Small for Some Stations**
**Problem:**
The constant `OBSERVATION_PUBLICATION_LAG_DAYS = 2` is **hardcoded** and assumes that **all stations** publish observations within 2 days. However, if a station (e.g., a new one) has a **longer publication lag**, the trainer would **fetch incomplete data** and treat it as complete.

**Why it matters:**
This would **silently train on incomplete observations**, leading to **biased models**. The issue would only be detected **after the fact** (e.g., when CRPS scores degrade).

**Fix:**
- Make `OBSERVATION_PUBLICATION_LAG_DAYS` **configurable per-station** (with a default of 2).
- Add a **monitoring check** that alerts if a station’s observations are still arriving after the lag period.

**Severity:** **HIGH** (Silent model degradation.)

#### **(C) `city_timezone` Returns `None` for a New City**
**Problem:**
If a **new city** is added to `CITY_TIMEZONES` but its **IANA timezone is invalid** (e.g., a typo), `city_timezone` will return `None`, and `latest_closed_local_day` will also return `None`. In `trainer.py` and `bias_trainer.py`, this causes the city to be **silently excluded** from training:
```python
if anchor is None:
    unresolved_cities.append(city)
    continue  # <-- Silent exclusion
```
**Why it matters:**
The operator would **not know** that a city is missing from training unless they manually check logs. This is a **fail-open** because the system continues running, but **some cities are not trained**.

**Fix:**
- Log a **warning** (already done) **and** emit a **metric** (e.g., `weather_unresolved_cities_count`) that can be monitored.
- Add a **pre-commit check** that validates all `CITY_TIMEZONES` entries against the system’s IANA database.

**Severity:** **MEDIUM** (Silent exclusion of data, but not a correctness issue for existing cities.)

---

---

### **3. Factual Claims in Prose That Are Wrong/Unsupported**
#### **(A) Incorrect Count of Split City-Days**
**Claim (in docstring):**
> "Measured on gmk 2026-09-16, over all 6,892 settled weather rows. [...] city-days carrying more than one distinct realized_value: 14 over all settled rows, 8 over the rows `_SCAN` returns"

**Problem:**
The docstring says:
> "The census is taken over the rows `_SCAN` returns, which excludes the 171 rows the earlier IEM pass already flagged; removing those collapses exactly 6 of the 14 city-days to a single value, leaving 8."

But the **actual code** in `classify()` counts splits **only among the rows it checks** (i.e., those that are **parsed and have a timezone**). If some of the **171 IEM-flagged rows** were part of split city-days but **not parsed** (e.g., due to a contract parsing error), they would **not** be included in the 14 count, meaning the **8** number could be **higher than expected**.

**What the code actually does:**
- The `splits` count is derived from `city_days`, which is built **only from rows that are successfully placed** (`placed = locate(contract_id)` is not `None`).
- If a **flagged row** (from the IEM pass) was part of a split but **failed to parse**, it would **not** be in `city_days`, so the split would **not** be collapsed.

**Fix:**
Clarify that the **14** and **8** counts are **only for rows that are successfully parsed and placed**. Add:
> "Note: These counts exclude rows that could not be parsed or placed on a station calendar."

**Severity:** **MEDIUM** (Misleading documentation, but not a correctness issue in the code.)

#### **(B) Incorrect Statement About `git log --all -S`**
**Claim (in docstring):**
> "Searched across every ref in this repository on 2026-09-16, `weather_settle:iem_delta_gt_3f` appears in NO committed file — `git log --all -S` returns nothing"

**Problem:**
The claim is **technically correct** (the string does not appear in committed files), but it **implies** that the **171 rows** were flagged by a **non-merged tool**. However, the **real issue** is that the **quarantine reason string is not traceable to any code**, meaning:
- There is **no way to restore** those rows programmatically.
- The **provenance** of those rows is **lost**.

**What the code actually does:**
- The script **correctly** leaves those rows untouched (due to `_SCAN` excluding them).
- But the docstring **does not** explain **why** this is a problem (i.e., that the rows are **orphaned** with no way to undo the quarantine).

**Fix:**
Add:
> "This means those 171 rows are **effectively permanent quarantines** with no programmatic way to restore them, as no merged tool owns that reason string."

**Severity:** **LOW** (Documentation nit, but important for operational clarity.)

#### **(C) Incorrect Implication About `station_tz.local_day_has_closed` Being the "One Place" for Earliness Figures**
**Claim (in docstring):**
> "Those five figures are not restated here as this script's own measurement: they are `station_tz.local_day_has_closed`'s, which says it is the one place they live, and re-deriving them on 2026-09-16 reproduced all five to three decimals."

**Problem:**
The **earliness figures** (NY 3.986h, MIA 3.989h, etc.) are **not stored in `station_tz.local_day_has_closed`**—they are **measured values** from the **settlement sweep**. The function `local_day_has_closed` **computes** whether a day has closed, but it does **not** store or return those figures.

**What the code actually does:**
- The figures are **derived from the ledger** (as stated in the domain facts).
- The docstring **incorrectly implies** that the function **contains** those values.

**Fix:**
Change to:
> "Those five figures were measured from the ledger and are **not** stored in `station_tz.local_day_has_closed`; they are **reproduced** by re-running the settlement logic with the same margin."

**Severity:** **LOW** (Misleading, but not a functional issue.)

---

---

### **4. Defensibility of Row Flagging Choices**
#### **Current Behavior:**
- Flags rows where `local_day_has_closed(city, target_date, now=settled_at) is False`.
- **Does not flag** rows where:
  - The city cannot be parsed (`unresolved`).
  - The `settled_at` is naive (`unresolved`).
  - The city has no timezone (`unresolved`).
  - The row was already quarantined by another pass (excluded by `_SCAN`).

#### **Is This Defensible?**
✅ **Yes**, but with **one caveat**:
- The **structural predicate** (settled before local day closed) is **correct** and **aligned with the fix in PR #2134**.
- **Not flagging unresolved rows** is **defensible** because:
  - They are **not provably contaminated** (they might be correct).
  - Flagging them would **require an oracle** (e.g., manual review).
- **Not re-stamping already-quarantined rows** is **defensible** because:
  - It preserves **provenance** (the IEM pass owns its rows).
  - It avoids **silent reassignment** of quarantine reasons.

#### **Where I Would Draw the Line Differently:**
- **Flag unresolved rows where the city is unknown but the contract is parseable.**
  - **Why?** If a city is **not in `CITY_TIMEZONES`**, it means the **station’s timezone is missing**, which is **strong evidence** that the settlement was done on the **wrong calendar** (UTC instead of local).
  - **Evidence to settle it:**
    - Check if the **contract’s city** is in `CITY_TIMEZONES`.
    - If not, **flag it** (because the settlement **definitely** used the wrong calendar).
    - If yes, but `city_timezone` returns `None` (e.g., IANA zone missing), **leave it unresolved** (because the issue is **environmental**, not structural).

#### **Suggested Change:**
Modify `classify()` to **flag rows where the city is parseable but not in `CITY_TIMEZONES`**:
```python
placed = locate(contract_id)
if placed is None:
    unresolved["unparsed_or_unknown_city"] += 1
    continue
city, target_date = placed
if city not in CITY_TIMEZONES:  # <-- NEW: Flag if city is known but unmapped
    to_flag.append(str(prediction_id))
    continue
```
**Severity:** **MEDIUM** (Improves correctness by catching a known defect pattern.)

---

---

### **5. Correctness, Reversibility, and Operator Understanding**
#### **(A) Correctness**
✅ **The core logic is correct:**
- The predicate (`local_day_has_closed`) is **the same as the fix in PR #2134**.
- The **oracle is not reimplemented** (avoids drift).
- The **margin is consistent** (60 minutes).

⚠️ **Potential Issues:**
1. **DST transitions with large margins** (as in **§1**) could cause **incorrect day calculations**.
2. **New cities without timezones** are **silently excluded** (as in **§4**).

#### **(B) Reversibility**
✅ **Fully reversible:**
- `--restore` **only** unflags rows with `quarantine_reason = REASON`.
- **No data is deleted** (only `quarantined` and `quarantine_reason` are modified).
- **Idempotent** (re-running with `--execute` does nothing if rows are already flagged).

⚠️ **One gap:**
- The **171 IEM-flagged rows** **cannot be restored** by any merged tool (as noted in the docstring). This is **not a flaw in this script**, but it **should be documented more prominently** (e.g., in a `WARNING` log at startup).

#### **(C) Operator’s Ability to Understand After the Fact**
✅ **Good:**
- **Detailed logging** (counts of flagged/unflagged/resolved splits).
- **Explicit warnings** for unresolved rows and prior quarantines.
- **Dry-run by default** (prevents accidental execution).

⚠️ **Could be improved:**
1. **Add a `--explain` flag** that prints **why a specific row was flagged** (e.g., `city=LAX, target_date=2026-09-08, settled_at=2026-09-09T00:01:24Z, local_close=2026-09-09T07:00:00-07:00`).
2. **Log the margin used** (currently hardcoded to 60 minutes in `local_day_has_closed` but not visible in the script’s output).
3. **Emit structured metrics** (e.g., `quarantine_weather_truncated_rows_total{city,reason}`) for monitoring.

**Severity:** **LOW** (Nice-to-have, not critical.)

---

---
---
### **Summary of Actionable Feedback**
| **Issue** | **Severity** | **Problem** | **Fix** |
|-----------|-------------|-------------|---------|
| DST transition with large margin | **HIGH** | `latest_closed_local_day` may miscompute days when margin spans DST | Add explicit DST test with margin spanning transition |
| Naive `now` in `strategy_wrapper.py` | **CRITICAL** | Silent failure if `datetime.now(UTC)` returns naive | Explicitly validate `now.tzinfo` before calling `latest_closed_local_day` |
| `OBSERVATION_PUBLICATION_LAG_DAYS` too small | **HIGH** | Silent training on incomplete data for slow stations | Make per-station, add monitoring |
| New city without timezone | **MEDIUM** | Silent exclusion from training | Log warning + emit metric |
| Split city-day count accuracy | **MEDIUM** | Docstring implies 14→8 collapse is exact, but depends on parseability | Clarify that counts exclude unparseable rows |
| Orphaned IEM quarantine reason | **LOW** | Docstring doesn’t emphasize that 171 rows are permanently orphaned | Add explicit warning about no restore path |
| Earliness figures misattributed | **LOW** | Docstring says figures "live" in `local_day_has_closed` | Clarify they are measured, not stored |
| Unmapped cities not flagged | **MEDIUM** | Known defect pattern (missing timezone) not caught | Flag rows where city is parseable but not in `CITY_TIMEZONES` |
| Operator understanding | **LOW** | No per-row explanation or structured metrics | Add `--explain` and metrics |

---
### **Final Verdict**
**The code is well-designed and mostly correct**, with **strong alignment** between the quarantine predicate and the fix in PR #2134. The **biggest risks** are:
1. **Silent failures** (naive `now` in `strategy_wrapper.py`, `OBSERVATION_PUBLICATION_LAG_DAYS` too small).
2. **DST edge cases** in `latest_closed_local_day` with large margins.
3. **Orphaned quarantines** (171 rows with no restore path).

**Recommendations:**
1. **Fix the `strategy_wrapper.py` naive `now` issue (CRITICAL).**
2. **Add DST margin-spanning tests (HIGH).**
3. **Make `OBSERVATION_PUBLICATION_LAG_DAYS` configurable (HIGH).**
4. **Flag unmapped cities (MEDIUM).**
5. **Clarify docstring inaccuracies (MEDIUM/LOW).**

**The rest is solid.** The test coverage is **good**, the logic is **sound**, and the operational safeguards (dry-run, idempotency, restore scoping) are **well-implemented**.

---


---
*Claude Code reviews natively — reconcile these with your own analysis.*
