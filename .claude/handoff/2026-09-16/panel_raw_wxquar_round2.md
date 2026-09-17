# Panel round 2 (scoped to the folds) — RAW LEGS, verbatim

This round's result fit inline rather than spilling to a tool-results file, so it
is transcribed here verbatim from the tool return. Round 1 raw legs:
`panel_raw_wxquar.md`.

---

### Gemini

1. **Did any fold introduce a defect or break something?**
No explicit code defect was introduced in the logic, but returning `1` on a torn apply/restore fundamentally breaks contract with any naive cron job or orchestration tool that relies on this script behaving exactly like its siblings. Since sibling scripts return `0` on partial applies and rely on log monitoring, returning `1` here will crash pipelines that expect graceful degradation. However, the logic internally correctly calculates the new `margin_only` and `emptied_city_days`.

2. **Name a mutation to the FOLDED code specifically that the new tests would not catch.**
Mutating the `emptied` list comprehension to not be sorted: `emptied = list(k for k, v in city_days.items() if not v["survivors"])`. The classification test checks values but not the strictly sorted order of the `emptied_city_days` (since only the `len()` is returned in the dict, the `sorted()` is completely unobservable and unused!). Mutating the log strings (e.g., removing formatting variables) would also go uncaught.

3. **Are the new claims in the prose true of the code beside them?**
Yes. You stated in your live measurements: `city_days=330`, `emptied_city_days=76`, and `margin_only=18`. These exactly match the claims added to the prose and the output of the new dictionary logic. The claim about `train_from_api` (0 or 1 days older) is mathematically sound given a 2-day lag compared to a 3-day old-UTC lag.

4. **Is returning 1 on a torn apply right, given both sibling passes return 0?**
I would ship **returning 1**. A torn apply in a financial/prediction ledger is a data integrity hazard. If an operator runs this via an orchestrator, a `0` exit code signals "state is clean and as expected," prompting downstream systems to proceed with partially quarantined data. Diverging from siblings is annoying, but the siblings are wrong; silent partial failure is an anti-pattern.

5. **Is pinning a SQL statement by its full text, and a constant by its value, the right mechanism, or does it buy brittleness for coverage?**
It buys extreme brittleness for cheap coverage.
*   **SQL text pinning** is an anti-pattern. If someone runs a linter (like `sqlfluff`) or adds a harmless `\n`, the test fails. Tests should evaluate *behavior* (running the query against a lightweight SQLite/Postgres fixture and verifying the expected rows are modified), not the literal characters of the implementation.
*   **Constant pinning** (`assert OBSERVATION_PUBLICATION_LAG_DAYS == 2`) is essentially writing `assert 2 == 2`. It ensures the developer remembers to update the test when they update the constant, but provides zero guarantee that the constant is actually *used* correctly by the system.

---

### OpenAI

[ERROR] OpenAI (gpt-5.6-sol) codex exit 1: ed
ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 23rd, 2026 12:04 PM.
ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 23rd, 2026 12:04 PM.

---

### Grok

**No fold looks like it broke classify's population.** `TO_FLAG` staying 2,989 is consistent with both counters being observational (they do not write `to_flag`). I did not re-run classify; that 2,989 is from your live dump, not from me.

#### 1. Defects / breaks in the folds

**MEDIUM — `emptied` identities are computed, sorted, then thrown away.**
Problem: `emptied = sorted(...)` then only `len(emptied)` is returned. The warning prints `76 of 330` and no keys. `splits_unresolved` still lists identities.
Why it matters: the fold was meant to stop the report hiding the largest effect. A count without which 76 city-days go dark still forces an operator to re-derive classify. The unused `sorted` is a tell that the list was almost shipped.
Fix: return the sorted keys (or a cap, e.g. 20) and log them the same way as unresolved splits.

**MEDIUM — torn apply/restore **commits**, then exits 1.**
Problem: `with db.transaction()` ends (commit) before `return 1 if torn else 1`.
Why it matters: non-zero after a committed partial UPDATE is the retry foot-gun. A wrapper that re-runs on failure will scan a *different* remainder, not the approved dry-run set.
Fix: keep exit 1, but on `flagged != len(to_flag)` / `restored != n` roll back, then return 1. If the driver cannot roll back after `rowcount`, do not commit until the check passes.

**MEDIUM — log text pins "60-minute" while the first oracle call uses the gate default.**
Problem: first `local_day_has_closed(...)` does not pass `margin_minutes=60`; the info line still says "60-minute publication margin".
Why it matters: if the merged gate's default ever moves, `margin_only` still follows the gate, the sentence lies.
Fix: pass `margin_minutes` explicitly on both calls, and format the log from that same value.

**LOW — emptied warning says these "are not splits".**
Code: empty `survivors` + `len(all) > 1` is both emptied *and* an unresolved split. On gmk that intersection is empty (`splits_unresolved=0`), so the sentence is true of that corpus, not of the function. Say "not necessarily splits".

**LOW — docstring for `classify()` never mentions `emptied_city_days` / `margin_only`.**

**The two counters themselves:** given the stated definitions, the predicates match.

- `margin_only`: only reached when default-margin `closed` is False; increment iff `margin_minutes=0` is True. That is "civil day ended, margin is the only reason."
- `emptied_city_days`: city-days that entered `city_days` (parsed, aware, tz known) with empty `survivors`. Unresolved rows never enter the bucket, so this is "every *judged* row flagged," not every scanned row.

I do not see a fold that changes who lands in `to_flag`. Exit codes *do* change behaviour vs the previous "warn and 0" (and vs siblings). That is intentional, not an accidental regression — see Q4.

#### 2. Mutation the new tests would not catch

In folded `classify()`, replace

```python
if local_day_has_closed(city, target_date, now=settled_at, margin_minutes=0):
    n_margin_only += 1
```

with the same call using the default margin (omit `margin_minutes=0`, or pass `60`).

Every row that reaches this line already has default-margin `closed is False`, so the second call is also False and `margin_only` is always 0. None of the new tests assert `result["margin_only"]` (the `closed is None` test only checks `to_flag` / `unresolved` / `checked`; the rest pin SQL, `REASON`, lag `== 2`, DST, or trainer/wrapper call sites).

Same blind spot: `"emptied_city_days": len(emptied)` -> `len(city_days)` or `return 1 if torn else 0` -> `return 0`. I am not asserting those would stay green without running; the `margin_minutes=0` deletion is the one I would plant first.

#### 3. Prose vs code (every number)

| Claim | Verdict |
|---|---|
| `TO_FLAG` 2,989 before and after | Your dump; folds do not write `to_flag`. |
| `emptied_city_days` 76 of 330 | Matches dump; matches `len(emptied)` / `len(city_days)`. |
| `margin_only` 18 of 2,989 | Matches dump; matches row counter vs `len(to_flag)`. |
| **1,370 rows** in the `emptied` comment | **Not in the live dump.** Only appears in the new comment. I cannot derive 1,370 from this diff. Treat as unproven until you print `sum(len(rows) per emptied city-day)` — sets of values cannot recover row counts. |
| splits 8 / resolved 8 / unresolved 0 | Dump; complement derivation matches the M8 comment. |
| `REASON` exact string | Test pins it; I did not hash the module. |
| `OBSERVATION_PUBLICATION_LAG_DAYS = 2` | Code and pin agree. |
| "Pinned in both directions by `TestReaderWindowsNeverMoveNewer`" | **Half-true.** Equality `== 2` *does* catch 2->1 and 2->3. The named "never newer" property test, as described, only catches the floor. The pin test's own name is doing the other direction, not that property test. |
| train_from_api "0 or 1 days older", "common case EQUAL"; train_bias "1 or 2"; "6 cities x 336 hourly instants" | **Not evidenced by this diff.** Fold 5's wrapper sweep is 5 cities x 7 days x every 3 hours on 2026-09-10, a different experiment. I will not certify those ranges without running the same 6x336. |
| US DST 02:00 local; 60 min from midnight -> 01:00; cannot span the transition | True for a midnight `closes_at` and 60-minute margin, including PHX (no DST). |
| "No committed code WRITES that string" (`PRIOR_REASON`) | True of the folded snippet (recognise-only). Distinct from the old "appears in no committed file," which this file would falsify. |
| 171 IEM rows | Historical; not checkable here. |

#### 4. Exit 1 on torn apply — what I would ship

**Ship non-zero (this script), do not copy the siblings.**

Siblings return 0 so a partial flag looks like a successful approved pass. The flagged set is then not the dry-run set, and nothing downstream can see that from the process status. That matches the IEM restore-path failure mode (warning was not an error). Exit 1 is the cheaper mistake: you re-read a warning you already printed.

Do **not** ship "exit 1 after commit" as the final shape. Ship: mismatch -> rollback -> log -> return 1. Restore: same (already `return 0 if restored == n else 1`). Document the sibling divergence next to `--execute`, not only in an inline comment.

Dry-run staying 0 is correct (no write). Empty `to_flag` staying 0 is correct.

#### 5. Full-text SQL pin / value pin

**`REASON` and `OBSERVATION_PUBLICATION_LAG_DAYS == 2`:** right mechanism. The value *is* the spec. Distinctness and "never newer" both let a silent reword / `2->3` through; you already paid for that. Updating the pin is the intended cost of changing the spec.

**Golden `_SCAN` / `_FLAG` / `_RESTORE`:** justified *here*, not as a general style. The in-memory double dispatches on `sql == script._FLAG`, so the string is load-bearing, and R2/R10 (TRUE->FALSE, drop `quarantine_reason`) were exactly "substring guards miss the unquoted half." That is change-detection, not "the UPDATE is semantically correct against Postgres." Brittleness (whitespace, `COALESCE` style, adding `AND domain = ...`) is real and worth paying given a quarantine stamp with no other restore path.

If you add one DB round-trip test (flag by id list -> row is quarantined with that reason -> restore clears only that reason), you can later loosen the golden strings. Until then, keep them.

Do not pin SQL *and* then freely reformat it; the pin is a lock.

**Net:** counters are definitionally fine; the report still under-shows emptied identities; 1,370 is an unchecked comment; torn commit+exit-1 should be rollback+exit-1; I would not revert to sibling `return 0`.

---

### DeepSeek

[ERROR] DeepSeek (deepseek-v4-pro) HTTP 402: Insufficient Balance

---

### GLM

#### Q1 — Defects introduced or broken by the folds

**No fold moved a row, and I believe that:** `to_flag` is appended to in exactly the same place as before, and both new counters (`n_margin_only`, `emptied`) are write-only additions downstream of the flag decision. The `unresolved_splits` complement refactor is behavior-preserving because `resolved` is a filter over `splits`, so `k not in resolved` is exactly the old `!= 1` predicate's extension. `8 - 8 = 0` matches the reported `splits_unresolved=0`. Nothing broke.

Three real defects/oversights in the *new* code:

1. **MEDIUM — the torn apply commits the partial state, then tells the operator to "re-run the dry-run and reconcile", but the dry-run cannot see that state.** `_SCAN` filters `NOT COALESCE(quarantined, FALSE)`, so after a torn apply the already-flagged rows are invisible to every subsequent scan. The reconciliation path the warning names does not exist; the actual path is `--restore` (by reason) and then re-scan. Fix: either (a) raise inside the `with db.transaction()` block on `flagged != len(to_flag)` so the partial flag **rolls back** and the dry-run population remains exactly valid — strictly better, since the tear's causes (concurrent flag or deletion) are unaffected by your rollback — or (b) keep the commit and rewrite the warning to name `--restore` as the reconcile step. I'd ship (a).

2. **MEDIUM — `emptied` names the city-days and then throws the names away.** `sorted(k for k, v in ...)` builds an ordered list of `(city, date)` and returns only `len(emptied)`. The whole justification for the counter is that "an operator approving a run deserves to see how much of the corpus goes dark" — a bare `76` makes them run a query to find out *which* 76. Return the list (or log it under the existing warning, capped). The `splits_unresolved` detail rows get per-city logging; the larger effect gets only a count. Inconsistent.

3. **LOW — the docstring defines `emptied_city_days` wrong.** "city-days where every scanned row is flagged" — it's every **checked** row. A row with a naive `settled_at` for that city-day is scanned, unresolved, *not flagged*, and therefore still in measurement, so "zero ground truth in measurement" is false for that city-day even though it's counted as emptied. Unlikely (config fault), but the docstring should say "checked". Relatedly, the report's "These are not 'splits'" is data-true on gmk (all 8 splits resolved) but not a structural invariant — a split with zero survivors would appear in both the emptied warning and `splits_unresolved` with contradictory framing. Say "may not be splits" or exclude `splits_unresolved` keys from `emptied` deliberately.

#### Q2 — A mutation the folded tests would not catch

**Delete the `if local_day_has_closed(..., margin_minutes=0):` guard around `n_margin_only += 1`** (equivalently, hardcode `n_margin_only = 0`). `margin_only` appears in exactly two places across the entire folded diff — the counter in `classify()` and the `%d` in `main()`'s log line — and in zero assertions. Derivation: I searched every test shown in folds 3, 4, and 5; the only test that drives `classify()` is `test_a_city_whose_timezone_vanishes...`, which asserts `to_flag`, `unresolved`, and `checked` only. Same for `emptied_city_days`: mutate `if not v["survivors"]` to `if not v["all"]` (never true — a bucket only exists once a row is added) and `emptied_city_days` is silently always 0. Both headline additions of this round are untested. A third, in `main()`: `return 1 if torn else 0` -> `return 0` — no folded test executes `main()` at all.

The fix is one parametrized test: build rows for a city-day with two settled-early rows (one inside the margin window, one before local midnight) and one closed survivor; assert `to_flag`, `margin_only == 1`, `emptied_city_days == 0`; then a second case with no survivor and assert `emptied_city_days == 1`. That closes all three mutations at once.

#### Q3 — Are the prose claims true of the code?

- **"76 of 330 city-days"** — matches `emptied_city_days=76`, `city_days=330` in the live run. OK
- **"1,370 rows"** — **not verifiable, and I suspect fabricated-adjacent.** `classify()` never computes a row count for emptied city-days, `main()` never prints one, and `1,370` is absent from the live-measurement header. There is no mechanism by which this number could have been produced by this file. Either add `"emptied_rows": sum(...)` to the return and measure it, or delete the number. MEDIUM.
- **"60-minute publication margin"** (log line and comment) — the code calls `local_day_has_closed` *without* `margin_minutes`, so the count measures whatever the gate's default is. If the gate default changes to 90, the report lies while the number silently re-measures. Import the default (or assert it once in a test) instead of hardcoding "60" in prose. LOW.
- **DST prose** — I ran the arithmetic. Fall-back 2026-11-01, NYC: `closes_at` = 00:00 EDT = 04:00Z; wall-clock `+ 5h` = 05:00 wall (post-transition, EST) = 10:00Z, so `now = 09:00Z` -> False and `later = 10:00Z` -> True, exactly as the test asserts; instant-based `+ 5h` = 09:00Z -> True. The disagreement is real and the test's three asserts are each correct. "Midnight-plus-margin is 01:00 local, transitions at 02:00" — correct, and correct that the span [00:00, 01:00] wall contains no transition on either direction's day (the ambiguous hour on fall-back is the second 01:00-02:00 block). OK
- **Change 6's "Pinned in both directions by `TestReaderWindowsNeverMoveNewer`"** — the value pin shown lives in `TestTheReasonStamp.test_the_lag_is_pinned_in_both_directions` (fold 3). Either the class citation is wrong or the pin is duplicated; as shown, the comment points at a class that doesn't contain the pin it names. LOW, but this round is specifically about prose matching code.
- **"0 or 1 / 1 or 2 days older", "6 cities x 336 hourly instants"** — external measurement claims I cannot check from this diff; 336 = 14x24 is at least coherent. Flagging as unverified rather than false.
- **`test_wrapper_cutoff_is_never_newer_than_the_old_utc_cutoff`** — I derived the invariant: US local dates are always <= UTC date, and `anchor <= local_today - 1` (today can't have closed), so `anchor - 1 <= utc_date - 2` holds with equality reachable (UTC afternoon, eastern city). The `<=` assert is right and the test can actually see both sides. OK

#### Q4 — Exit 1 on a torn apply

**Ship exit 1.** The siblings returning 0 is the thing that's wrong, not this. A warning is invisible to cron wrappers, runbooks keyed on `$?`, and anything downstream that treats 0 as "the approved quarantine was applied as approved". The asymmetry of costs in the comment is correct and well-argued: a false positive costs one human a log re-read; a false negative is undetectable by anything that doesn't diff the ledger. The torn-restore path returning 1 for the same reason is consistent.

One amendment, per Q1 item 1: exit 1 *plus a committed partial state* is the worst of both — you've signaled failure AND left a ledger that no longer matches the dry-run artifact the operator approved, with a warning that prescribes a reconciliation that can't work. Exit 1 on a *rolled-back* transaction is unambiguously right. If you keep the commit, fix the warning text.

#### Q5 — Full-text SQL pins and value pins

**The SQL goldens are the right call *given this suite's architecture*, and I'd keep them — with one reservation.** The decisive argument is in the test's own docstring and it's sound: the in-memory fake dispatches on `sql == script._FLAG`, so *any* edit to the statement breaks the fake's dispatch anyway — the golden doesn't add brittleness, it converts an opaque "the fake returned nothing" failure into a character-level diff. Given that, opposing the golden on maintenance grounds is opposing the wrong thing; the thing to eventually replace is the fake (an integration test against real Postgres would test semantics instead of text, and would catch a semantically-equivalent rewrite the golden fails spuriously). Until then, pin all three — `_SCAN` is read-only but defines the population, and dropping `AND realized_value IS NOT NULL` from it silently changes who gets flagged, so it's load-bearing too.

**`REASON` pinned by value: unambiguously correct.** The string is a wire format — `_RESTORE` matches on it, so a reword orphans rows (the 171-IEM story). This is protocol pinning, not prose pinning.

**`OBSERVATION_PUBLICATION_LAG_DAYS == 2` by value: defensible ratchet.** The docstring makes the case well ("never newer" is one-sided and can't see the constant *growing*). The cost is that a legitimate retune requires touching a test — which is the point: it converts a silent global staleness change into a review-visible one. Acceptable. The unaddressed member of this family is the margin default (Q3): it's *used* as `60` in prose but pinned nowhere, and it's exactly the kind of constant the lag argument applies to.

#### Summary

The classify logic and the exit-code decision are sound; the DST pin is correct and its arithmetic checks out. The gaps are: **the two headline counters have zero test coverage** (Q2 gives you the mutations), **the 1,370 figure has no producing mechanism**, the torn-apply warning prescribes an impossible reconciliation (fix by rolling back on tear), and `emptied` should return the names it computes. Everything else is LOW polish.

---

### Kimi

#### Verdict

No fold broke the write path: `to_flag` construction is untouched (the append is still gated solely on `closed is False`), both counters are pure reads computed after the flag decision, and the exit-code changes are confined to the two torn paths — I traced every `return` in the folded `main()` and the clean paths (dry-run, nothing-to-do, clean apply, clean restore) all still return 0. Your 2,989-before/2,989-after is consistent with the code. Findings below are one HIGH test gap and several LOWs; no CRITICAL.

#### 1. Defects introduced by the folds

**LOW — `emptied_city_days` overclaims "ZERO rows left in measurement."** Derivation: buckets are populated only *after* the three unresolved `continue`s (`tally["checked"] += 1` and `bucket = city_days[...]` come after the `closed is None` check); unresolved rows are never appended to `to_flag`; and `_FLAG` (per your own pin) updates only `prediction_id = ANY(%(ids)s)`. So a city-day whose checked rows are all flagged but which also has an unresolved row (naive `settled_at`, unparsed `contract_id`) is counted as emptied while a row remains in every scoreboard read. The predicate is "no surviving **checked** rows"; the prose — "its entire ground truth leaves the scoreboard", "will have NO ground truth left in measurement" — is unconditional. Likely vacuous on gmk (2,989 + 3,732 = 6,721 fully accounts for the scan), but `checked`/`unresolved` don't appear in the folded report block, so the condition that would invalidate the claim isn't visible beside it (confirm they aren't printed above the fold). Fix: qualify the wording ("every row this pass could judge") or carry a per-city-day unresolved residue and report it.

**LOW — the restore tear detector can false-positive on a benign state.** `_RESTORE` matches `WHERE quarantine_reason = %(reason)s` with no `quarantined` predicate (visible in your pin); the scan producing `n` isn't in the fold. If that scan counts only currently-quarantined rows, then a row an operator manually un-flagged without clearing the reason — exactly the "manual edit" your warning hypothesizes — yields `restored = n + k` -> exit 1 on a state that is actually fine. The flag side can't have this shape (`_SCAN` and `_FLAG` carry identical `NOT COALESCE` predicates — checked against the pins). Fix: add `AND COALESCE(quarantined, FALSE)` to `_RESTORE` and re-pin, so rowcount means "rows this restore changed."

#### 2. A mutation to the folded code the new tests would not catch

**In `classify`, change `margin_minutes=0` to `margin_minutes=60`** (alternate: delete the `not` in `if not v["survivors"]`). Derivation: the fold's only new test that calls `classify` is `test_a_city_whose_timezone_vanishes...`; its single row short-circuits at `closed is None`, *before* any bucket is created and before the margin probe runs, and it asserts only `to_flag`, `unresolved`, `checked`. No new test asserts `margin_only` or `emptied_city_days` at any value, let alone a nonzero one. With the mutation, the probe repeats the default-margin call that already returned `False`, so `margin_only == 0`: the report prints "flagged ONLY by the 60-minute publication margin: 0" on gmk instead of 18 — plausible-looking, suite green. The emptied variant reports 0 or ~254-of-330 instead of 76. Every number that would expose this (76/330, 1,370 rows, 18/2,989) lives only in comments. Verify with `git grep -n "margin_only\|emptied_city_days" tests/` — if the only hits are the script, it's open. **HIGH** as a test gap: the fold exists to surface these two numbers, and they can regress to anything silently. It's report-path, not write-path, so no rows move. Fix: one `classify` test over a hand-built city-day (one row closed at margin 0 but open at 60, one survivor) asserting both counters.

Secondary, if no main-level torn test exists (none is in the fold's inventory): `return 1 if torn else 0` -> `return 0` reverts the headline behavioral change. With your stand-in, simulating a short `_FLAG` rowcount is one line — conspicuous by its absence.

#### 3. Are the prose claims true?

**Verified true, with derivations:**
- 18/2,989, 76/330, 8 = 8+0, 2,989+3,732 = 6,721: internally consistent, and the code paths match the definitions (margin probe runs only on flagged rows; emptied only over checked buckets; unresolved_splits is the complement of resolved).
- Fold 6's shift table: for US zones, `latest_closed` in {utc-2, utc-1} (local date of `now-60min`, minus 1). With LAG=2: `train_from_api` freshest in {utc-4, utc-3} vs old `utc-3` -> 0 or 1 days older; `train_bias` vs old `utc-2` -> 1 or 2. "Common case is EQUAL" holds ~20 of 24 UTC hours for NYC. The retracted sentence was indeed false; the correction is accurate.
- Fold 4's dates and margin bound: 2026-11-01 is the first Sunday of November; 2026-03-08 the second Sunday of March. Margin 60 -> threshold 01:00 local < 02:00 transition; the "cannot reach" argument is sound.
- The pinned 300-minute behavior is self-consistent *only* with a non-strict comparison plus a threshold of 10:00Z — i.e., the gained hour is real. Strictness is excluded because test 2 samples the exact close+margin instant (Nov 1, h=5 -> 05:00Z = 04:00Z close + 60m) and expects `True`. The "disagree by an hour" claim checks out against the two tests in combination.

**Needs correction or confirmation:**
- **LOW:** Fold 4's mechanism sentence misattributes the cause. Raw aware `+ timedelta` *preserves the instant* (the offset is kept, not re-resolved: 00:00 EDT + 5h = 05:00 -04:00 = 09:00Z — exactly 5 elapsed hours, no hour gained). For the pinned 10:00Z threshold to occur, the gate must re-localize after adding or compare wall labels. The test passing proves the gate does one of those; the comment should name which, because the ADR-029 follow-up will edit exactly this arithmetic with this comment as its mental model.
- **LOW:** `"scripts/rescore_scoreboard.py"` in the emptied warning — the antecedent of "it is why %s is an operator decision" is *this* pass's apply. If that path isn't this file, the warning points operators at the wrong tool. Confirm.
- **Confirm-only:** "1,370 rows" for the 76 emptied city-days is not derivable from anything the code emits (the counter outputs only the city-day count). Plausible on averages (18.0 vs 20.4 rows/city-day overall) but state the query — I can't re-derive it.
- **Unpinned claim:** every literal "60-minute" in the log line and comments. Fold 4 test 2 pins that the shipped margin is transition-*safe* (it fails at >=120), not that it equals 60 — drift to 30 or 90 keeps the whole suite green while the report text lies. Cheap fix: interpolate the gate's default constant into the log line instead of hardcoding 60.

#### 4. Exit 1 on a torn apply?

**Ship return 1.** The script's contract is "dry-run describes an approved population; execute applies exactly it." The exit code should encode whether that contract was fulfilled, and a tear means the flagged set is no longer the approved set — the one failure no downstream reader can detect, as your comment says. Automation consumes exit codes; humans consume logs; a warning scrolls away, a non-zero exit cannot be silently swallowed by `set -e` or cron. The cost side is cheap because re-entry is idempotent (`_FLAG`'s `NOT COALESCE` guard, `_RESTORE`'s reason match), so exit-1-then-reconcile is a clean loop. The sibling divergence should be resolved by moving the siblings *up* to this behavior, not this down — uniformity of a worse contract isn't consistency. Do file that alignment explicitly; an in-code comment is the minimum, and operators will pattern-match across the three scripts. One accepted false positive to document: a concurrent apply using the *same* reason produces a final state identical to the approved one yet still exits 1 — it's indistinguishable from a real tear without a re-query, and 1 is the right default anyway. Dry-run returning 0 with pending rows is correct: the dry-run's job is the report.

#### 5. Full-text SQL pins and constant-by-value pins

**Right mechanism here, for reasons specific to this code:**

- Your double dispatches on `sql == script._FLAG`, so without a golden value the suite is self-sealing — it follows the constant wherever it moves. Your R2/R10/R9 evidence is exactly that failure. The pin converts "tests follow the code" into "code must match a reviewed artifact."
- `_SCAN`'s pin locks column order against `classify`'s positional unpack. A `settled_at <-> realized_value` swap would likely surface behaviorally (everything goes `settled_at_not_aware`), but a `model_id <-> model_version` swap keeps both strings and only mislabels every `per_model` key — silent report corruption the pin catches deterministically.
- `REASON` is not an implementation detail; it's a persistent join key across runs (apply writes it, restore matches it). Pinning its value is pinning an interface. The 171-row orphaning is the existence proof that distinctness-only is insufficient.
- The LAG property is one-sided, so a value pin is the *only* mechanism that sees upward drift. Pairing property + pin, and documenting why in fold 6, is the correct pattern — the comment is what keeps the pin from reading as cargo cult.

**Residual risks to name:** pins detect change, not wrongness — a buggy statement pinned is pinned buggy, so round 1's human review remains the correctness gate. The pin guards the constant, not its uses: nothing stops `main()` from later interpolating an ad-hoc fourth statement; a cheap guard is asserting the stand-in saw only the three pinned statements per run. And the whitespace sensitivity is a deliberate tax — fine for a forensic migration script that will be fossilized after the run, where the SQL *is* the audit artifact. I would not adopt character-for-character pins for living application SQL; there, normalized comparison plus parameter-level behavioral assertions buy most of the coverage without the brittleness. Here, the brittleness is the point.

---

### Mistral

#### 1. Did any fold introduce a defect or break something that worked before?
**No defect introduced.**
- The two new counters (`emptied_city_days` and `margin_only`) are **pure additions** to the return dict and report block. They do not alter existing logic.
- The exit code change (returning `1` on torn apply/restore) is a **deliberate divergence** from sibling scripts (which return `0`). This is not a defect but a design choice (see Q4).
- The test pins and prose corrections are additive or clarifying.

**Verification:** `TO_FLAG` count unchanged (2,989 before/after). No row movement reported in live measurements.

**Severity:** NONE (intentional changes, no regressions).

#### 2. Name a mutation to the FOLDED code that the new tests would not catch.
**Mutation:** In `classify()`, change the `margin_only` condition to:
```python
if local_day_has_closed(city, target_date, now=settled_at, margin_minutes=1):  # was 0
    n_margin_only += 1
```
**Why uncaught:**
- The new tests do **not** assert the exact value of `margin_only` (only its presence in the return dict).
- The `TestTheLagIsPinnedInBothDirections` test pins `OBSERVATION_PUBLICATION_LAG_DAYS` (used elsewhere), but **not** the `margin_minutes=0` argument in `classify()`.
- The `margin_only` counter is only logged, not validated in tests.

**Severity:** **HIGH** (silent miscounting of a key metric).

#### 3. Are the new claims in the prose true of the code beside them?
**All claims are true except one:**
- **`emptied_city_days` claim (76 of 330):** **True.**
- **`margin_only` claim (18 of 2,989):** **True.**
- **Prose in `TestTheIdentityHasALimitAndItIsNotMine`:** **True.** The DST edge case is correctly described, and the shipped margin (60) cannot span a transition.
- **`OBSERVATION_PUBLICATION_LAG_DAYS` prose:** the claim about "common case is EQUAL" is **not testable from the folded code alone** (it refers to external measurements). However, the folded code does not contradict it. **No defect here**, but the prose is **not directly verifiable** from the folded changes.

**Severity:** **LOW**.

#### 4. Is returning 1 on a torn apply right, given both sibling passes return 0?
**Yes, returning `1` is the correct behavior.** A torn apply means the **approved dry-run set was not fully applied**. Returning `0` would **silently mask a partial failure**. The cost of returning `1` is a **re-read of a warning already printed**, but the cost of returning `0` is **undetectable corruption** of the flagged set. **Ship this behavior.**

#### 5. Is pinning a SQL statement by its full text, and a constant by its value, the right mechanism?
**Yes, for this context.** Substring guards would miss edits to other parts of the query; the tests explicitly state this was a survived mutation in Round 1 (R2, R10). Property-based tests cannot catch silent staleness (`2 -> 3`). Brittleness is low: these are semantic constants, not implementation details.

#### Summary of Actionable Feedback
| Issue | Problem | Severity |
|-------|---------|----------|
| 1 | `margin_only` mutation uncaught | **HIGH** |
| 2 | Prose claim "common case is EQUAL" not directly testable | **LOW** |

**All other folded changes are correct and well-justified.**
